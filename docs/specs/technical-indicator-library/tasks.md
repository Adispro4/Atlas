# Implementation Plan: Technical Indicator Library

## Overview

Bottom-up implementation of the `src/indicators/` package following the module dependency graph: leaf-first (`core.py` validation helpers), then simple indicators (SMA/EMA), momentum indicators (RSI/MACD/Bollinger), multi-array indicators (ATR/ADX/Stochastic), session-aware indicators (VWAP/OBV), adapter layer, protocol layer, and finally package integration with property-based tests. Each block concludes with explicit verification gates.

## Tasks

- [x] 1. Package skeleton and parameter validation (leaf layer)
  - [x] 1.1 Create package structure and `_validate_period` / `_validate_arrays_equal_length` helpers
    - Create `src/indicators/__init__.py` as empty placeholder (will be finalized in Block 8)
    - Create `src/indicators/core.py` with `_validate_period(period, *, min_value=1, max_value=None, name="period")` and `_validate_arrays_equal_length(*arrays, names=None)` private helpers
    - `_validate_period` rejects `bool` explicitly first (Python's bool subclasses int), then raises `TypeError` for non-integer, `ValueError` for below minimum or above maximum
    - `_validate_arrays_equal_length` raises `ValueError` if any array lengths differ
    - No Python-level loops — validation only
    - **Requirement Trace**: Req 1.7, Req 9.5, Req 10.5, Req 15.1, Req 15.2
    - **Files Modified**: `src/indicators/__init__.py`, `src/indicators/core.py`
    - **Dependencies**: None
    - **Testing Criteria**: `python -c "from src.indicators.core import _validate_period; _validate_period(5)"`
    - **Estimated Complexity**: Low

  - [x] 1.2 Create test scaffold and parameter validation edge case tests
    - Create `tests/unit/indicators/__init__.py`
    - Create `tests/unit/indicators/conftest.py` with shared fixtures: synthetic OHLCV arrays (50/200/10000 elements), random generator with fixed seed, canonical test DataFrames
    - Create `tests/unit/indicators/test_core.py` with tests for `_validate_period` and `_validate_arrays_equal_length`
    - Test cases: negative period → `ValueError`, zero period → `ValueError`, float period → `TypeError`, string period → `TypeError`, `True`/`False` (bool) → `TypeError` (explicit bool rejection), `period > max_value` → `ValueError`, mismatched array lengths → `ValueError`, equal length arrays → pass
    - **Requirement Trace**: Req 1.7, Req 9.5, Req 10.5
    - **Files Modified**: `tests/unit/indicators/__init__.py`, `tests/unit/indicators/conftest.py`, `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 1.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py -v`
    - **Estimated Complexity**: Low

- [x] 2. Checkpoint — Validate Block 1
  - Run `pytest tests/unit/indicators/ -v` and `ruff check src/indicators/` — ensure all tests pass and zero lint violations.

- [x] 3. Simple indicators — SMA and EMA
  - [x] 3.1 Implement `sma()` in `src/indicators/core.py`
    - Vectorized implementation using `np.cumsum` for rolling arithmetic mean
    - NaN for first `(period - 1)` positions; all-NaN if `period > len(data)`; empty input → empty output
    - Uses `_validate_period(period, min_value=1)`
    - GPU-ready: use `np.full_like` for output initialization
    - **Requirement Trace**: Req 4.1, Req 4.2, Req 4.3, Req 4.4, Req 4.5, Req 4.6, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 1.1
    - **Testing Criteria**: `python -c "from src.indicators.core import sma; import numpy as np; r=sma(np.array([1.,2.,3.,4.,5.]),3); print(r)"`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Write unit tests for `sma()`
    - Known-output test: `sma([1,2,3,4,5], period=3)` → `[NaN, NaN, 2.0, 3.0, 4.0]`
    - Edge cases: `period=1` (identity), `period > len(data)` (all NaN), empty array → empty array, single element, NaN propagation in window, `period < 1` raises `ValueError`
    - **Requirement Trace**: Req 4.1, Req 4.2, Req 4.3, Req 4.4, Req 4.5, Req 4.6
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 3.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestSMA -v`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `ema()` in `src/indicators/core.py`
    - Forward-pass loop with Wilder's smoothing: `alpha = 2 / (period + 1)`
    - Seed value = SMA of first `period` values at index `period - 1`
    - NaN for first `(period - 1)` positions; all-NaN if `len(data) < period`
    - Uses `_validate_period(period, min_value=2, max_value=2000)`
    - Comment: `# Sequential recurrence — cannot be vectorized (accepted deviation from NFR-1.2)`
    - **Requirement Trace**: Req 5.1, Req 5.2, Req 5.3, Req 5.4, Req 5.5, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 3.1 (uses `sma` internally for seed)
    - **Testing Criteria**: `python -c "from src.indicators.core import ema; import numpy as np; r=ema(np.array([1.,2.,3.,4.,5.]),3); print(r)"`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Write unit tests for `ema()`
    - Known-output test against hand-computed values (small array, period=3)
    - Recurrence verification: check `ema[i] = data[i] * alpha + ema[i-1] * (1 - alpha)` holds within 1e-10
    - NaN-mid-array propagation: insert NaN at position 5 in a 20-element array, verify all subsequent EMA positions are NaN
    - Edge cases: `len(data) < period` (all NaN), `period=2` (minimum valid), `period > 2000` → `ValueError`
    - **Requirement Trace**: Req 5.1, Req 5.2, Req 5.3, Req 5.4, Req 5.5, Req 3.5
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 3.3
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestEMA -v`
    - **Estimated Complexity**: Low

- [x] 4. Checkpoint — Validate Block 2
  - Run `pytest tests/unit/indicators/ -v` — ensure all tests pass.

- [x] 5. Momentum indicators — RSI, MACD, Bollinger Bands
  - [x] 5.1 Implement `rsi()` in `src/indicators/core.py`
    - Wilder's smoothing (`alpha = 1/period`) on gains and losses arrays
    - NaN for first `period` positions (one extra for diff operation)
    - Returns values in [0.0, 100.0]; 100.0 when all gains, 0.0 when all losses
    - Uses `_validate_period(period, min_value=2)`
    - **Requirement Trace**: Req 6.1, Req 6.2, Req 6.3, Req 6.4, Req 6.5, Req 6.6, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 3.3 (uses Wilder's smoothing pattern)
    - **Testing Criteria**: `python -c "from src.indicators.core import rsi; import numpy as np; r=rsi(np.arange(1.,21.),14); print(r)"`
    - **Estimated Complexity**: Medium

  - [x] 5.2 Write unit tests for `rsi()`
    - Known-output test against hand-computed RSI values
    - Bounds verification: all non-NaN values in [0, 100]
    - NaN-mid-array propagation: insert NaN at position 8 in a 30-element array, verify subsequent RSI values are NaN
    - Edge cases: all-gains → 100.0, all-losses → 0.0, `len(data) < period + 1` → all NaN, constant input
    - **Requirement Trace**: Req 6.1, Req 6.2, Req 6.3, Req 6.4, Req 6.5, Req 6.6, Req 3.5
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 5.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestRSI -v`
    - **Estimated Complexity**: Low

  - [x] 5.3 Implement `macd()` in `src/indicators/core.py`
    - `macd_line = ema(data, fast_period) - ema(data, slow_period)`
    - `signal_line = ema(macd_line[non-NaN region], signal_period)` re-embedded into full-length array
    - `histogram = macd_line - signal_line`
    - Validates `fast_period < slow_period`, all periods >= 2
    - Warmup = `slow_period + signal_period - 2`
    - **Requirement Trace**: Req 7.1, Req 7.2, Req 7.3, Req 7.4, Req 7.5, Req 7.6
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 3.3 (uses `ema()`)
    - **Testing Criteria**: `python -c "from src.indicators.core import macd; import numpy as np; m,s,h=macd(np.arange(1.,50.),12,26,9); print(m[-5:])"`
    - **Estimated Complexity**: Medium

  - [x] 5.4 Write unit tests for `macd()`
    - Algebraic decomposition: verify `macd_line = ema(fast) - ema(slow)` within 1e-10
    - Verify `histogram = macd_line - signal_line`
    - Warmup verification: first `slow_period + signal_period - 2` positions are NaN
    - Edge cases: `fast_period >= slow_period` → `ValueError`, `period < 2` → `ValueError`
    - **Requirement Trace**: Req 7.1, Req 7.2, Req 7.3, Req 7.4, Req 7.5, Req 7.6
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 5.3
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestMACD -v`
    - **Estimated Complexity**: Low

  - [x] 5.5 Implement `bollinger_bands()` in `src/indicators/core.py`
    - `middle = sma(data, period)`, rolling population std (ddof=0)
    - `upper = middle + num_std * rolling_std`, `lower = middle - num_std * rolling_std`
    - NaN for first `(period - 1)` positions
    - Validates `period >= 2`, `num_std >= 0.0` (negative raises `ValueError`)
    - **Requirement Trace**: Req 8.1, Req 8.2, Req 8.3, Req 8.4, Req 8.5, Req 8.6, Req 8.7, Req 8.8, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 3.1 (uses `sma()`)
    - **Testing Criteria**: `python -c "from src.indicators.core import bollinger_bands; import numpy as np; u,m,l=bollinger_bands(np.arange(1.,21.),10,2.0); print(u[-3:])"`
    - **Estimated Complexity**: Medium

  - [x] 5.6 Write unit tests for `bollinger_bands()`
    - Band ordering: `upper >= middle >= lower` at all non-NaN positions
    - `num_std=0` → all three bands collapse to SMA
    - `num_std < 0` → `ValueError` raised
    - ddof=0 verification against known population std calculation
    - Edge cases: `period < 2` → `ValueError`, constant input → std=0 → bands collapse
    - **Requirement Trace**: Req 8.1, Req 8.2, Req 8.3, Req 8.4, Req 8.5, Req 8.6, Req 8.7, Req 8.8
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 5.5
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestBollingerBands -v`
    - **Estimated Complexity**: Low

- [x] 6. Checkpoint — Validate Block 3
  - Run `pytest tests/unit/indicators/ -v` — ensure all tests pass.

- [x] 7. Multi-array indicators — ATR, ADX, Stochastic
  - [x] 7.1 Implement `atr()` in `src/indicators/core.py`
    - True Range: `max(high[i]-low[i], abs(high[i]-close[i-1]), abs(low[i]-close[i-1]))` for i>=1; `high[0]-low[0]` for i=0
    - Wilder's smoothing: initial ATR = mean of first `period` TR values; subsequent `ATR[i] = ATR[i-1] * (period-1)/period + TR[i]/period`
    - NaN for first `(period - 1)` positions
    - Validates equal-length arrays and `period >= 1`
    - **Requirement Trace**: Req 9.1, Req 9.2, Req 9.3, Req 9.4, Req 9.5, Req 9.6, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 1.1 (`_validate_arrays_equal_length`)
    - **Testing Criteria**: `python -c "from src.indicators.core import atr; import numpy as np; r=atr(np.array([5.,6.,7.]),np.array([1.,2.,3.]),np.array([3.,4.,5.]),2); print(r)"`
    - **Estimated Complexity**: Medium

  - [x] 7.2 Write unit tests for `atr()`
    - Non-negativity: all non-NaN ATR values >= 0
    - Known-output test against hand-computed True Range and Wilder's smoothing
    - NaN-mid-array propagation: insert NaN in close array at position 5, verify subsequent ATR values are NaN
    - Edge cases: mismatched array lengths → `ValueError`, `period < 1` → `ValueError`, single bar
    - **Requirement Trace**: Req 9.1, Req 9.2, Req 9.3, Req 9.4, Req 9.5, Req 9.6, Req 3.5
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 7.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestATR -v`
    - **Estimated Complexity**: Low

  - [x] 7.3 Implement `adx()` in `src/indicators/core.py`
    - +DM, -DM calculation per design spec (directional movement rules)
    - Wilder's smoothing on +DM, -DM, and TR over `period`
    - +DI = (smoothed_+DM / smoothed_TR) * 100, -DI = (smoothed_-DM / smoothed_TR) * 100
    - DX = abs(+DI - -DI) / (+DI + -DI) * 100; DX=0 when +DI+-DI=0
    - Second Wilder's smoothing on DX over `period` to produce ADX
    - NaN for first `(2*period - 1)` positions; values in [0, 100]
    - Validates equal-length arrays and `period >= 2`
    - **Requirement Trace**: Req 10.1, Req 10.2, Req 10.3, Req 10.4, Req 10.5, Req 10.6, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 7.1 (shares Wilder's smoothing pattern)
    - **Testing Criteria**: `python -c "from src.indicators.core import adx; import numpy as np; r=adx(np.random.default_rng(42).random(50)+50,np.random.default_rng(42).random(50)+48,np.random.default_rng(42).random(50)+49,14); print(r[-5:])"`
    - **Estimated Complexity**: High

  - [x] 7.4 Write unit tests for `adx()`
    - Bounds verification: all non-NaN ADX in [0, 100]
    - DX=0 when +DI+-DI=0 (no directional movement edge case)
    - Known-output test against small hand-computed dataset
    - Edge cases: mismatched arrays → `ValueError`, `period < 2` → `ValueError`
    - **Requirement Trace**: Req 10.1, Req 10.2, Req 10.3, Req 10.4, Req 10.5, Req 10.6
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 7.3
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestADX -v`
    - **Estimated Complexity**: Low

  - [x] 7.5 Implement `stochastic()` in `src/indicators/core.py`
    - `%K = ((close - lowest_low) / (highest_high - lowest_low)) * 100` over `k_period` rolling window
    - Zero-range guard: if `highest_high == lowest_low`, set `%K = 50.0`
    - `%D = sma(percent_k, d_period)` (SMA of %K over d_period)
    - NaN for first `k_period - 1` positions (%K), first `k_period + d_period - 2` positions (%D)
    - Values in [0, 100] for both outputs
    - Validates equal-length arrays and `k_period >= 1`, `d_period >= 1`
    - **Requirement Trace**: Req 11.1, Req 11.2, Req 11.3, Req 11.4, Req 11.5, Req 11.6, Req 11.7, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 3.1 (uses `sma()`), Task 1.1 (`_validate_arrays_equal_length`)
    - **Testing Criteria**: `python -c "from src.indicators.core import stochastic; import numpy as np; k,d=stochastic(np.arange(1.,21.),np.arange(0.,20.),np.arange(0.5,20.5),14,3); print(k[-3:])"`
    - **Estimated Complexity**: Medium

  - [x] 7.6 Write unit tests for `stochastic()`
    - Bounds verification: %K and %D in [0, 100]
    - Zero-range test: constant high/low/close → %K = 50.0
    - Known-output against hand-computed values
    - Edge cases: `k_period < 1` → `ValueError`, `d_period < 1` → `ValueError`, mismatched arrays → `ValueError`
    - **Requirement Trace**: Req 11.1, Req 11.2, Req 11.3, Req 11.4, Req 11.5, Req 11.6, Req 11.7
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 7.5
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestStochastic -v`
    - **Estimated Complexity**: Low

- [x] 8. Checkpoint — Validate Block 4
  - Run `pytest tests/unit/indicators/ -v` — ensure all tests pass.

- [x] 9. Session-aware indicators — VWAP and OBV
  - [x] 9.1 Implement `vwap()` in `src/indicators/core.py`
    - Fully vectorized using `np.cumsum` with session-boundary resets via segment masking
    - `VWAP[i] = cumsum(price * volume)[since_session_start] / cumsum(volume)[since_session_start]`
    - Session resets at each index in `session_start_indices`; index 0 is implicit session start
    - Zero-volume carry-forward: if volume=0 and previous VWAP exists, carry forward; if first position of session, return NaN
    - Validates `price` and `volume` equal length; validates `session_start_indices` bounds (non-negative, < len(price))
    - `session_start_indices=None` or empty → treat entire array as one session
    - No Python loops over array elements
    - **Requirement Trace**: Req 12.1, Req 12.2, Req 12.3, Req 12.4, Req 12.5, Req 12.6, Req 12.7, Req 12.8, Req 12.9, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 1.1 (`_validate_arrays_equal_length`)
    - **Testing Criteria**: `python -c "from src.indicators.core import vwap; import numpy as np; r=vwap(np.array([10.,11.,12.]),np.array([100.,200.,150.]),None); print(r)"`
    - **Estimated Complexity**: High

  - [x] 9.2 Write unit tests for `vwap()`
    - Session reset verification: VWAP resets cumulative calculation at session boundaries
    - Zero-volume carry-forward test
    - Formula identity: `VWAP[i] = cumsum(price*volume) / cumsum(volume)` within 1e-10
    - Edge cases: `session_start_indices=None` → single session, mismatched lengths → `ValueError`, out-of-bounds indices → `ValueError`, negative indices → `ValueError`, empty arrays
    - **Requirement Trace**: Req 12.1, Req 12.2, Req 12.3, Req 12.4, Req 12.5, Req 12.6, Req 12.7, Req 12.8, Req 12.9
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 9.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestVWAP -v`
    - **Estimated Complexity**: Medium

  - [x] 9.3 Implement `obv()` in `src/indicators/core.py`
    - Vectorized using `np.sign(np.diff(close))` to determine volume direction
    - `OBV[0] = volume[0]`; up bar adds, down bar subtracts, flat unchanged
    - Cumulative sum of signed volume via `np.cumsum`
    - Validates equal-length arrays; empty arrays → return empty float64 array
    - **Requirement Trace**: Req 13.1, Req 13.2, Req 13.3, Req 13.4, Req 13.5, Req 13.6, Req 13.7, Req 16.3
    - **Files Modified**: `src/indicators/core.py`
    - **Dependencies**: Task 1.1 (`_validate_arrays_equal_length`)
    - **Testing Criteria**: `python -c "from src.indicators.core import obv; import numpy as np; r=obv(np.array([10.,11.,10.,12.]),np.array([100.,200.,150.,300.])); print(r)"`
    - **Estimated Complexity**: Low

  - [x] 9.4 Write unit tests for `obv()`
    - Known-output test: verify against hand-computed OBV for small dataset
    - Equal-close test: OBV unchanged when `close[i] == close[i-1]`
    - Edge cases: empty arrays → empty array, mismatched lengths → `ValueError`, single element → `volume[0]`
    - **Requirement Trace**: Req 13.1, Req 13.2, Req 13.3, Req 13.4, Req 13.5, Req 13.6, Req 13.7
    - **Files Modified**: `tests/unit/indicators/test_core.py`
    - **Dependencies**: Task 9.3
    - **Testing Criteria**: `pytest tests/unit/indicators/test_core.py::TestOBV -v`
    - **Estimated Complexity**: Low

- [x] 10. Checkpoint — Validate Block 5 + Performance Benchmark
  - Run `pytest tests/unit/indicators/ -v` — ensure all tests pass.
  - Run performance benchmark to validate NFR-1.1 (<1ms on 10K elements): `python -c "import time; from src.indicators.core import sma, ema, rsi, atr; import numpy as np; rng=np.random.default_rng(42); d=rng.random(10000); h=d+1; l=d-1; c=d; t=time.perf_counter_ns(); sma(d,20); print(f'SMA: {(time.perf_counter_ns()-t)/1e6:.2f}ms'); t=time.perf_counter_ns(); ema(d,20); print(f'EMA: {(time.perf_counter_ns()-t)/1e6:.2f}ms'); t=time.perf_counter_ns(); rsi(d,14); print(f'RSI: {(time.perf_counter_ns()-t)/1e6:.2f}ms'); t=time.perf_counter_ns(); atr(h,l,c,14); print(f'ATR: {(time.perf_counter_ns()-t)/1e6:.2f}ms')"`

- [x] 11. DataFrameAdapter (adapter layer)
  - [x] 11.1 Create `src/indicators/adapter.py` with `DataFrameAdapter` class
    - Static `extract(df, column)` method
    - Returns 1-D contiguous float64 array via `np.ascontiguousarray(df[column].to_numpy(dtype=np.float64))`
    - Independent copy — modifying result does not affect source DataFrame
    - Catches `KeyError` from pandas and re-raises with informative message listing available columns
    - Catches internal coercion errors and raises exclusively `TypeError` with column name and actual dtype
    - Preserves NaN values in their positions
    - Imports: `numpy`, `pandas` only
    - **Requirement Trace**: Req 2.1, Req 2.2, Req 2.3, Req 2.4, Req 2.5, Req 2.6, Req 2.7, Req 15.3
    - **Files Modified**: `src/indicators/adapter.py`
    - **Dependencies**: None (independent module)
    - **Testing Criteria**: `python -c "from src.indicators.adapter import DataFrameAdapter; import pandas as pd; import numpy as np; df=pd.DataFrame({'close':[1.,2.,3.]}); r=DataFrameAdapter.extract(df,'close'); print(r, r.dtype, r.flags['C_CONTIGUOUS'])"`
    - **Estimated Complexity**: Medium

  - [x] 11.2 Write unit tests for `DataFrameAdapter`
    - Create `tests/unit/indicators/test_adapter.py`
    - Valid extraction: correct dtype, contiguous memory, values match
    - Memory independence: modifying extracted array does not affect source DataFrame
    - NaN preservation: NaN values in column appear in extracted array
    - Missing column → `KeyError` with informative message listing available columns
    - Non-numeric column (e.g., string dtype) → exclusively `TypeError` (no other exception escapes)
    - Empty DataFrame extraction
    - Single-row DataFrame extraction
    - **Requirement Trace**: Req 2.1, Req 2.2, Req 2.3, Req 2.4, Req 2.5, Req 2.6
    - **Files Modified**: `tests/unit/indicators/test_adapter.py`
    - **Dependencies**: Task 11.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_adapter.py -v`
    - **Estimated Complexity**: Low

- [x] 12. Checkpoint — Validate Block 6
  - Run `pytest tests/unit/indicators/test_adapter.py -v` — ensure all tests pass.

- [x] 13. Custom indicator protocol (protocol layer)
  - [x] 13.1 Create `src/indicators/custom.py` with `IndicatorProtocol` and `validate_custom_indicator()`
    - `IndicatorProtocol` using `typing.Protocol` with `@runtime_checkable`
    - `__call__` signature: `(self, data: np.ndarray, **kwargs) -> np.ndarray`
    - `validate_custom_indicator(fn)` implementation:
      - Probe array: `np.random.default_rng(seed=0xDEAD_BEEF).random(100)`
      - Copy probe for mutation check
      - Invoke `fn(probe)` — if raises, wrap in `TypeError`
      - Check result is `np.ndarray`, dtype is `float64`, length equals input length
      - Check input not mutated via `np.array_equal(probe, probe_copy, equal_nan=True)`
      - Each failure → specific `TypeError` message
    - Imports: `numpy`, `typing` only
    - **Requirement Trace**: Req 14.1, Req 14.2, Req 14.3, Req 14.4, Req 14.5, Req 15.2
    - **Files Modified**: `src/indicators/custom.py`
    - **Dependencies**: None (independent module)
    - **Testing Criteria**: `python -c "from src.indicators.custom import validate_custom_indicator; import numpy as np; validate_custom_indicator(lambda d: np.full_like(d, np.nan)); print('PASS')"`
    - **Estimated Complexity**: Medium

  - [x] 13.2 Write unit tests for `IndicatorProtocol` and `validate_custom_indicator()`
    - Create `tests/unit/indicators/test_custom.py`
    - Valid indicator passes: conforms to protocol, correct output
    - Wrong return type (returns list) → `TypeError`
    - Wrong dtype (returns int32 array) → `TypeError`
    - Wrong length (returns shorter array) → `TypeError`
    - Mutates input → `TypeError`
    - Raises exception during execution → `TypeError` wrapping original
    - **Requirement Trace**: Req 14.1, Req 14.2, Req 14.3, Req 14.4, Req 14.5
    - **Files Modified**: `tests/unit/indicators/test_custom.py`
    - **Dependencies**: Task 13.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_custom.py -v`
    - **Estimated Complexity**: Low

- [x] 14. Checkpoint — Validate Block 7
  - Run `pytest tests/unit/indicators/test_custom.py -v` — ensure all tests pass.

- [x] 15. Package integration and property-based tests
  - [x] 15.1 Finalize `src/indicators/__init__.py` with flat re-exports and `__all__`
    - Import all 10 indicator functions from `core.py`
    - Import `DataFrameAdapter` from `adapter.py`
    - Import `IndicatorProtocol` and `validate_custom_indicator` from `custom.py`
    - Declare `__all__` with alphabetically sorted list of all 13 public exports
    - Verify no forbidden imports (`src.live`, `src.backtest`, `src.data`)
    - **Requirement Trace**: Req 1.6, Req 15.1, Req 15.4
    - **Files Modified**: `src/indicators/__init__.py`
    - **Dependencies**: Task 9.3, Task 11.1, Task 13.1 (all modules complete)
    - **Testing Criteria**: `python -c "from src.indicators import __all__; print(sorted(__all__)); assert len(__all__) == 13"`
    - **Estimated Complexity**: Low

  - [x] 15.2 Write property test: Interface Invariant (Property 1)
    - **Property 1: Interface Invariant (Type, Length, No Mutation)**
    - **Validates: Req 1.2, Req 1.3, Req 3.3**
    - Create `tests/unit/indicators/test_properties.py`
    - Use Hypothesis to generate random float64 arrays and valid periods
    - For each indicator: assert return type is `np.ndarray`, dtype `float64`, length equals input, input unchanged
    - `# Feature: technical-indicator-library, Property 1: Interface Invariant`
    - **Requirement Trace**: Req 1.2, Req 1.3, Req 3.3
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_1 -v`
    - **Estimated Complexity**: Medium

  - [x] 15.3 Write property test: Determinism (Property 2)
    - **Property 2: Determinism**
    - **Validates: Req 1.5**
    - Call same indicator twice with identical inputs → byte-identical output via `np.array_equal(equal_nan=True)`
    - `# Feature: technical-indicator-library, Property 2: Determinism`
    - **Requirement Trace**: Req 1.5
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_2 -v`
    - **Estimated Complexity**: Low

  - [x] 15.4 Write property test: NaN Warmup Convention (Property 3)
    - **Property 3: NaN Warmup Convention**
    - **Validates: Req 3.1, Req 3.2, Req 3.3**
    - For non-NaN input of length N with lookback P: positions [0, P-2] are NaN, position P-1 is non-NaN; if N < P, all NaN
    - `# Feature: technical-indicator-library, Property 3: NaN Warmup Convention`
    - **Requirement Trace**: Req 3.1, Req 3.2, Req 3.3
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_3 -v`
    - **Estimated Complexity**: Medium

  - [x] 15.5 Write property test: Invalid Period Rejection (Property 4)
    - **Property 4: Invalid Period Rejection**
    - **Validates: Req 1.7, Req 4.3, Req 5.5, Req 6.6, Req 7.6, Req 8.8, Req 9.5, Req 10.5, Req 11.7**
    - For negative/zero/non-integer/bool periods: assert `ValueError` or `TypeError` raised
    - `# Feature: technical-indicator-library, Property 4: Invalid Period Rejection`
    - **Requirement Trace**: Req 1.7, Req 4.3, Req 5.5, Req 6.6, Req 7.6, Req 8.8, Req 9.5, Req 10.5, Req 11.7
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_4 -v`
    - **Estimated Complexity**: Medium

  - [x] 15.6 Write property test: DataFrameAdapter Extraction Correctness (Property 5)
    - **Property 5: DataFrameAdapter Extraction Correctness**
    - **Validates: Req 2.2, Req 2.5**
    - For valid DataFrame and column: extracted array is contiguous float64, independent copy, preserves NaN
    - `# Feature: technical-indicator-library, Property 5: DataFrameAdapter Extraction Correctness`
    - **Requirement Trace**: Req 2.2, Req 2.5
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_5 -v`
    - **Estimated Complexity**: Low

  - [x] 15.7 Write property test: DataFrameAdapter Missing Column (Property 6)
    - **Property 6: DataFrameAdapter Missing Column**
    - **Validates: Req 2.3**
    - For any DataFrame and non-existent column name: `KeyError` raised
    - `# Feature: technical-indicator-library, Property 6: DataFrameAdapter Missing Column`
    - **Requirement Trace**: Req 2.3
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_6 -v`
    - **Estimated Complexity**: Low

  - [x] 15.8 Write property test: SMA Equivalence to Naive (Property 7)
    - **Property 7: SMA Equivalence to Naive Implementation**
    - **Validates: Req 4.1, Req 4.6**
    - For every valid position i >= period-1: `sma[i] == mean(data[i-period+1:i+1])` within 1e-10
    - `# Feature: technical-indicator-library, Property 7: SMA Equivalence to Naive`
    - **Requirement Trace**: Req 4.1, Req 4.6
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_7 -v`
    - **Estimated Complexity**: Low

  - [x] 15.9 Write property test: EMA Recurrence Relation (Property 8)
    - **Property 8: EMA Recurrence Relation**
    - **Validates: Req 5.1, Req 5.2, Req 5.4**
    - Verify seed = mean(data[0:period]) and recurrence `ema[i] = data[i]*alpha + ema[i-1]*(1-alpha)` within 1e-10
    - `# Feature: technical-indicator-library, Property 8: EMA Recurrence Relation`
    - **Requirement Trace**: Req 5.1, Req 5.2, Req 5.4
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_8 -v`
    - **Estimated Complexity**: Low

  - [x] 15.10 Write property test: Bounded Indicator Range [0, 100] (Property 9)
    - **Property 9: Bounded Indicator Range [0, 100]**
    - **Validates: Req 6.2, Req 10.2, Req 11.5**
    - For RSI, ADX, Stochastic (%K, %D): all non-NaN values in [0.0, 100.0]
    - `# Feature: technical-indicator-library, Property 9: Bounded Indicator Range`
    - **Requirement Trace**: Req 6.2, Req 10.2, Req 11.5
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_9 -v`
    - **Estimated Complexity**: Medium

  - [x] 15.11 Write property test: MACD Algebraic Decomposition (Property 10)
    - **Property 10: MACD Algebraic Decomposition**
    - **Validates: Req 7.2, Req 7.4**
    - `macd_line == ema(data, fast) - ema(data, slow)` and `histogram == macd_line - signal_line` within 1e-10
    - `# Feature: technical-indicator-library, Property 10: MACD Algebraic Decomposition`
    - **Requirement Trace**: Req 7.2, Req 7.4
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_10 -v`
    - **Estimated Complexity**: Low

  - [x] 15.12 Write property test: Bollinger Band Ordering (Property 11)
    - **Property 11: Bollinger Band Ordering**
    - **Validates: Req 8.6, Req 8.7**
    - `upper >= middle >= lower` at all non-NaN positions; if `num_std==0` → all three equal
    - `# Feature: technical-indicator-library, Property 11: Bollinger Band Ordering`
    - **Requirement Trace**: Req 8.6, Req 8.7
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_11 -v`
    - **Estimated Complexity**: Low

  - [x] 15.13 Write property test: ATR Non-Negativity (Property 12)
    - **Property 12: ATR Non-Negativity**
    - **Validates: Req 9.6**
    - For valid high/low/close (high >= low): ATR >= 0 at all non-NaN positions
    - `# Feature: technical-indicator-library, Property 12: ATR Non-Negativity`
    - **Requirement Trace**: Req 9.6
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_12 -v`
    - **Estimated Complexity**: Low

  - [x] 15.14 Write property test: VWAP Formula Identity (Property 13)
    - **Property 13: VWAP Formula Identity**
    - **Validates: Req 12.3**
    - `VWAP[i] == cumsum(price*volume) / cumsum(volume)` since session start, within 1e-10
    - `# Feature: technical-indicator-library, Property 13: VWAP Formula Identity`
    - **Requirement Trace**: Req 12.3
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_13 -v`
    - **Estimated Complexity**: Medium

  - [x] 15.15 Write property test: OBV Equivalence to Naive (Property 14)
    - **Property 14: OBV Equivalence to Naive**
    - **Validates: Req 13.1, Req 13.2, Req 13.3, Req 13.4, Req 13.5**
    - Verify OBV matches naive loop: up→add, down→subtract, flat→unchanged
    - `# Feature: technical-indicator-library, Property 14: OBV Equivalence to Naive`
    - **Requirement Trace**: Req 13.1, Req 13.2, Req 13.3, Req 13.4, Req 13.5
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_14 -v`
    - **Estimated Complexity**: Low

  - [x] 15.16 Write property test: Custom Indicator Validation Rejects Non-Conforming (Property 15)
    - **Property 15: Custom Indicator Validation Rejects Non-Conforming Callables**
    - **Validates: Req 14.4, Req 14.5**
    - For callables violating protocol (wrong type/dtype/length/mutation): `TypeError` raised with specific message
    - `# Feature: technical-indicator-library, Property 15: Custom Indicator Validation`
    - **Requirement Trace**: Req 14.4, Req 14.5
    - **Files Modified**: `tests/unit/indicators/test_properties.py`
    - **Dependencies**: Task 15.1
    - **Testing Criteria**: `pytest tests/unit/indicators/test_properties.py::test_property_15 -v`
    - **Estimated Complexity**: Low

- [x] 16. Reference oracle tests against pandas-ta
  - [x] 16.1 Add `pandas-ta` to dev dependencies and write reference oracle test suite
    - Add `pandas-ta` to `pyproject.toml` `[project.optional-dependencies] dev`
    - Create `tests/unit/indicators/test_reference_oracle.py`
    - Use `pytest.importorskip("pandas_ta")` at module top for graceful skip if not installed
    - Use 200-bar synthetic OHLCV from `conftest.py` fixtures as test data
    - Compare SMA, EMA, RSI, MACD (all 3 outputs), Bollinger Bands (all 3 outputs), ATR, ADX, Stochastic (%K, %D), OBV against pandas-ta equivalents
    - Comparison on overlapping non-NaN region only (warmup conventions may differ)
    - Tolerance: `rtol=1e-10, atol=1e-10` for exact-match; document any wider tolerance with justification
    - VWAP excluded (pandas-ta does not support arbitrary session boundaries)
    - Each test function documents which pandas-ta function and parameters are used
    - **Requirement Trace**: NFR-4.3, AC-13
    - **Files Modified**: `pyproject.toml`, `tests/unit/indicators/test_reference_oracle.py`
    - **Dependencies**: Task 15.1 (all indicators implemented and exported)
    - **Testing Criteria**: `pytest tests/unit/indicators/test_reference_oracle.py -v`
    - **Estimated Complexity**: Medium

- [x] 17. Final checkpoint — Full suite verification
  - Run full test suite: `pytest tests/unit/indicators/ -v --tb=short`
  - Run linter: `ruff check src/indicators/ --no-fix`
  - Run formatter check: `ruff format --check src/indicators/`
  - Ensure all tests pass, zero lint violations, zero format violations.

## Notes

- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation with explicit terminal commands
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- Reference oracle tests compare outputs against `pandas-ta` for independent numerical verification (dev-only dependency; tests skip gracefully if not installed)
- No source code is generated in this task plan — only the structured execution order
- The implementation language is Python 3.12+ with numpy/pandas as specified in the design

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "11.1", "13.1"] },
    { "id": 1, "tasks": ["1.2", "3.1", "11.2", "13.2"] },
    { "id": 2, "tasks": ["3.2", "3.3"] },
    { "id": 3, "tasks": ["3.4", "5.1", "5.5", "7.1"] },
    { "id": 4, "tasks": ["5.2", "5.3", "5.6", "7.2", "7.3", "7.5", "9.3"] },
    { "id": 5, "tasks": ["5.4", "7.4", "7.6", "9.1", "9.4"] },
    { "id": 6, "tasks": ["9.2", "15.1"] },
    { "id": 7, "tasks": ["15.2", "15.3", "15.4", "15.5", "15.6", "15.7", "15.8", "15.9", "15.10", "15.11", "15.12", "15.13", "15.14", "15.15", "15.16", "16.1"] }
  ]
}
```

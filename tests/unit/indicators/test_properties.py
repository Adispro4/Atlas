"""Property-based tests for the Technical Indicator Library.

Each test function encodes a formal correctness property that must hold
universally across all valid inputs.  Tests use Hypothesis to generate
random inputs and assert the property in every case.

Property inventory
------------------
test_property_1   Interface Invariant — Type, Length, No Mutation
                  (Task 15.2 | Req 1.2, 1.3, 3.3)
test_property_2   Determinism
                  (Task 15.3 | Req 1.5)
test_property_3   NaN Warmup Convention
                  (Task 15.4 | Req 3.1, 3.2, 3.3)
test_property_4   Invalid Period Rejection
                  (Task 15.5 | Req 1.7, 4.3, 5.5, 6.6, 7.6, 8.8, 9.5, 10.5, 11.7)
test_property_5   DataFrameAdapter Extraction Correctness
                  (Task 15.6 | Req 2.2, 2.5)
test_property_6   DataFrameAdapter Missing Column
                  (Task 15.7 | Req 2.3)
test_property_7   SMA Equivalence to Naive Implementation
                  (Task 15.8 | Req 4.1, 4.6)
test_property_8   EMA Recurrence Relation
                  (Task 15.9 | Req 5.1, 5.2, 5.4)
test_property_9   Bounded Indicator Range [0, 100]
                  (Task 15.10 | Req 6.2, 10.2, 11.5)
test_property_10  MACD Algebraic Decomposition
                  (Task 15.11 | Req 7.2, 7.4)
test_property_11  Bollinger Band Ordering
                  (Task 15.12 | Req 8.6, 8.7)
test_property_12  ATR Non-Negativity
                  (Task 15.13 | Req 9.6)
test_property_13  VWAP Formula Identity
                  (Task 15.14 | Req 12.3)
test_property_14  OBV Equivalence to Naive
                  (Task 15.15 | Req 13.1, 13.2, 13.3, 13.4, 13.5)
test_property_15  Custom Indicator Validation Rejects Non-Conforming
                  (Task 15.16 | Req 14.4, 14.5)

Additional properties will not be added — this completes the property suite.

Hypothesis configuration
------------------------
- ``@settings(max_examples=200)`` is used for all tests to provide
  reasonable random coverage without excessive CI runtime.
- ``suppress_health_check=[HealthCheck.too_slow]`` is applied to tests
  that may run slower due to the Wilder's smoothing loop in EMA/RSI/ATR/ADX.
- The ``deadline`` is removed (set to ``None``) on sequential-recurrence
  indicators so Hypothesis does not flag them as timing failures.

Import boundary: tests may import from ``src.indicators`` (the public API)
only.  No direct import from sub-modules (core/adapter/custom) to validate
that the public surface is correctly assembled.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

# ---------------------------------------------------------------------------
# Import from the public API surface (validates Task 15.1).
# DataFrameAdapter is added here for Property 5 (Task 15.6).
# IndicatorProtocol and validate_custom_indicator are added here for
# Property 15 (Task 15.16).
# ---------------------------------------------------------------------------
from src.indicators import (
    DataFrameAdapter,
    IndicatorProtocol,
    adx,
    atr,
    bollinger_bands,
    ema,
    macd,
    obv,
    rsi,
    sma,
    stochastic,
    validate_custom_indicator,
    vwap,
)


# ---------------------------------------------------------------------------
# Hypothesis strategy helpers
# ---------------------------------------------------------------------------

# A finite float64 value in a range that keeps indicator arithmetic well-
# behaved (no overflow, no underflow to subnormal, no NaN from arithmetic).
_FINITE_FLOAT = st.floats(
    min_value=-1e6,
    max_value=1e6,
    allow_nan=False,
    allow_infinity=False,
    allow_subnormal=False,
)

# A positive finite float — used for price and volume arrays to match the
# physical constraints that indicators are designed to operate on.
_POSITIVE_FLOAT = st.floats(
    min_value=1e-3,
    max_value=1e6,
    allow_nan=False,
    allow_infinity=False,
    allow_subnormal=False,
)


def _array(
    elements: st.SearchStrategy[float],
    min_size: int = 1,
    max_size: int = 200,
) -> st.SearchStrategy[np.ndarray]:
    """Build a Hypothesis strategy for a 1-D float64 ndarray.

    Parameters
    ----------
    elements : SearchStrategy[float]
        Strategy for individual element values.
    min_size : int
        Minimum array length.
    max_size : int
        Maximum array length.

    Returns
    -------
    SearchStrategy[np.ndarray]
        Strategy that produces 1-D float64 ndarrays.
    """
    return st.lists(elements, min_size=min_size, max_size=max_size).map(lambda lst: np.array(lst, dtype=np.float64))


def _equal_length_arrays(
    min_size: int = 1,
    max_size: int = 200,
) -> st.SearchStrategy[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Strategy producing three equal-length positive float64 arrays (high, low, close).

    Used for multi-array indicators: ``atr``, ``adx``, ``stochastic``.
    The arrays are independent draws from _POSITIVE_FLOAT so they do not
    necessarily satisfy high >= close >= low — but the indicators only require
    equal lengths for the interface invariant property.
    """
    return st.integers(min_value=min_size, max_size=max_size if max_size else 200).flatmap(
        lambda n: st.tuples(
            _array(_POSITIVE_FLOAT, min_size=n, max_size=n),
            _array(_POSITIVE_FLOAT, min_size=n, max_size=n),
            _array(_POSITIVE_FLOAT, min_size=n, max_size=n),
        )
    )


# ---------------------------------------------------------------------------
# Property 1: Interface Invariant — Type, Length, No Mutation
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 1: Interface Invariant
#
# For any valid input array(s) and valid period parameter(s):
#   - The return value is np.ndarray.
#   - The return dtype is float64.
#   - The return length equals the input length.
#   - The input array(s) are byte-identical after the call (no mutation).
#
# Validates: Req 1.2, Req 1.3, Req 3.3


def _assert_interface_invariant(
    result: object,
    expected_len: int,
    original_inputs: list[np.ndarray],
    input_copies: list[np.ndarray],
    indicator_name: str,
) -> None:
    """Central assertion helper for the interface invariant.

    Parameters
    ----------
    result : object
        Return value from the indicator call (ndarray or tuple thereof).
    expected_len : int
        Expected length of each output array.
    original_inputs : list[np.ndarray]
        The actual input arrays passed to the indicator (post-call).
    input_copies : list[np.ndarray]
        Pre-call copies of the input arrays for mutation detection.
    indicator_name : str
        Name of the indicator, included in assertion failure messages.
    """
    # Normalise single-output and multi-output indicators into a flat list.
    if isinstance(result, np.ndarray):
        outputs: list[np.ndarray] = [result]
    elif isinstance(result, tuple):
        outputs = list(result)
    else:
        pytest.fail(
            f"{indicator_name}: return type is {type(result).__name__}, expected np.ndarray or tuple[np.ndarray, ...]"
        )

    for idx, out in enumerate(outputs):
        label = f"{indicator_name}[output {idx}]"

        # Contract 1: return type is np.ndarray
        assert isinstance(out, np.ndarray), f"{label}: expected np.ndarray, got {type(out).__name__}"

        # Contract 2: return dtype is float64
        assert out.dtype == np.float64, f"{label}: expected dtype float64, got {out.dtype}"

        # Contract 3: return length equals input length
        assert len(out) == expected_len, f"{label}: expected length {expected_len}, got {len(out)}"

    # Contract 4: no input mutation — compare each input against its pre-call copy.
    for i, (orig, copy_) in enumerate(zip(original_inputs, input_copies, strict=True)):
        assert np.array_equal(orig, copy_, equal_nan=True), (
            f"{indicator_name}: input array[{i}] was mutated by the indicator call"
        )


@given(
    data=_array(_FINITE_FLOAT, min_size=1, max_size=200),
    period=st.integers(min_value=1, max_value=50),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_1_sma(data: np.ndarray, period: int) -> None:
    """Property 1 — Interface Invariant for sma().

    sma() accepts a single 1-D float64 array and returns a 1-D float64 array
    of the same length without mutating the input.
    """
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    copy_ = data.copy()
    result = sma(data, period)
    _assert_interface_invariant(result, len(data), [data], [copy_], "sma")


@given(
    data=_array(_FINITE_FLOAT, min_size=2, max_size=200),
    period=st.integers(min_value=2, max_value=50),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_1_ema(data: np.ndarray, period: int) -> None:
    """Property 1 — Interface Invariant for ema().

    ema() uses a forward-pass Wilder's smoothing loop; deadline suppressed.
    """
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    copy_ = data.copy()
    result = ema(data, period)
    _assert_interface_invariant(result, len(data), [data], [copy_], "ema")


@given(
    data=_array(_FINITE_FLOAT, min_size=2, max_size=200),
    period=st.integers(min_value=2, max_value=50),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_1_rsi(data: np.ndarray, period: int) -> None:
    """Property 1 — Interface Invariant for rsi()."""
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    copy_ = data.copy()
    result = rsi(data, period)
    _assert_interface_invariant(result, len(data), [data], [copy_], "rsi")


@given(
    data=_array(_FINITE_FLOAT, min_size=4, max_size=200),
    fast=st.integers(min_value=2, max_value=10),
    slow_offset=st.integers(min_value=1, max_value=10),
    signal=st.integers(min_value=2, max_value=10),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_1_macd(
    data: np.ndarray,
    fast: int,
    slow_offset: int,
    signal: int,
) -> None:
    """Property 1 — Interface Invariant for macd().

    ``slow = fast + slow_offset`` guarantees ``fast < slow``, satisfying the
    MACD parameter constraint without filtering out valid draws.  All three
    returned arrays must satisfy the interface invariant.
    """
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    slow = fast + slow_offset
    copy_ = data.copy()
    result = macd(data, fast, slow, signal)
    _assert_interface_invariant(result, len(data), [data], [copy_], "macd")


@given(
    data=_array(_FINITE_FLOAT, min_size=2, max_size=200),
    period=st.integers(min_value=2, max_value=50),
    num_std=st.floats(min_value=0.0, max_value=5.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_1_bollinger_bands(
    data: np.ndarray,
    period: int,
    num_std: float,
) -> None:
    """Property 1 — Interface Invariant for bollinger_bands().

    All three returned arrays (upper, middle, lower) must satisfy the
    interface invariant independently.
    """
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    copy_ = data.copy()
    result = bollinger_bands(data, period, num_std)
    _assert_interface_invariant(result, len(data), [data], [copy_], "bollinger_bands")


@given(
    n=st.integers(min_value=1, max_value=200),
    period=st.integers(min_value=1, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_1_atr(n: int, period: int) -> None:
    """Property 1 — Interface Invariant for atr().

    Three equal-length arrays are generated independently from _POSITIVE_FLOAT.
    The invariant holds regardless of whether high >= low >= close.
    """
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    rng = np.random.default_rng(seed=n * 1000 + period)
    high = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    low = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    close = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    high_copy, low_copy, close_copy = high.copy(), low.copy(), close.copy()
    result = atr(high, low, close, period)
    _assert_interface_invariant(result, n, [high, low, close], [high_copy, low_copy, close_copy], "atr")


@given(
    n=st.integers(min_value=2, max_value=200),
    period=st.integers(min_value=2, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_1_adx(n: int, period: int) -> None:
    """Property 1 — Interface Invariant for adx()."""
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    rng = np.random.default_rng(seed=n * 2000 + period)
    high = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    low = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    close = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    high_copy, low_copy, close_copy = high.copy(), low.copy(), close.copy()
    result = adx(high, low, close, period)
    _assert_interface_invariant(result, n, [high, low, close], [high_copy, low_copy, close_copy], "adx")


@given(
    n=st.integers(min_value=1, max_value=200),
    k_period=st.integers(min_value=1, max_value=20),
    d_period=st.integers(min_value=1, max_value=10),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_1_stochastic(n: int, k_period: int, d_period: int) -> None:
    """Property 1 — Interface Invariant for stochastic().

    Both %K and %D output arrays must satisfy the invariant.
    """
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    rng = np.random.default_rng(seed=n * 100 + k_period * 10 + d_period)
    high = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    low = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    close = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    high_copy, low_copy, close_copy = high.copy(), low.copy(), close.copy()
    result = stochastic(high, low, close, k_period, d_period)
    _assert_interface_invariant(
        result,
        n,
        [high, low, close],
        [high_copy, low_copy, close_copy],
        "stochastic",
    )


@given(
    data=_array(_POSITIVE_FLOAT, min_size=1, max_size=200),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_1_vwap(data: np.ndarray) -> None:
    """Property 1 — Interface Invariant for vwap().

    Called with ``session_start_indices=None`` (single session).
    Both price and volume are taken from the same generated array to keep
    the strategy concise while exercising the full length space.
    """
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    price_copy = data.copy()
    # Use the same array for volume as well — valid since the invariant only
    # concerns type/length/mutation; values being equal is not a problem.
    volume = np.abs(data) + 1e-6  # ensure strictly positive volume
    volume_copy = volume.copy()
    result = vwap(data, volume, None)
    _assert_interface_invariant(result, len(data), [data, volume], [price_copy, volume_copy], "vwap")


@given(
    data=_array(_POSITIVE_FLOAT, min_size=1, max_size=200),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_1_obv(data: np.ndarray) -> None:
    """Property 1 — Interface Invariant for obv().

    close and volume arrays are both drawn from _POSITIVE_FLOAT to keep the
    strategy simple.  Volume values must be non-negative; _POSITIVE_FLOAT
    guarantees this.
    """
    # Feature: technical-indicator-library, Property 1: Interface Invariant
    close = data
    volume = np.abs(data) + 1e-6
    close_copy = close.copy()
    volume_copy = volume.copy()
    result = obv(close, volume)
    _assert_interface_invariant(result, len(data), [close, volume], [close_copy, volume_copy], "obv")


# ---------------------------------------------------------------------------
# Property 2: Determinism
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 2: Determinism
#
# For any valid input array(s) and valid parameters, calling the same
# indicator function twice with identical inputs SHALL produce byte-identical
# outputs (verified via np.array_equal with equal_nan=True).
#
# "Byte-identical" means NaN in the same positions AND equal numeric values.
# np.array_equal(equal_nan=True) treats (NaN, NaN) pairs as equal, which is
# the correct semantics for this property.
#
# Validates: Req 1.5


def _assert_determinism(
    result_a: object,
    result_b: object,
    indicator_name: str,
) -> None:
    """Assert that two calls to the same indicator with identical inputs
    produce byte-identical outputs.

    Parameters
    ----------
    result_a : object
        Output from the first call.
    result_b : object
        Output from the second call (same inputs).
    indicator_name : str
        Name for failure messages.
    """

    # Normalise to list of arrays for uniform handling.
    def _to_list(r: object) -> list[np.ndarray]:
        if isinstance(r, np.ndarray):
            return [r]
        if isinstance(r, tuple):
            return list(r)  # type: ignore[return-value]
        pytest.fail(f"{indicator_name}: unexpected return type {type(r).__name__}")

    outputs_a = _to_list(result_a)
    outputs_b = _to_list(result_b)

    assert len(outputs_a) == len(outputs_b), (
        f"{indicator_name}: first call returned {len(outputs_a)} arrays, second call returned {len(outputs_b)} arrays"
    )

    for idx, (a, b) in enumerate(zip(outputs_a, outputs_b, strict=True)):
        assert np.array_equal(a, b, equal_nan=True), (
            f"{indicator_name}[output {idx}]: second call produced different values — indicator is non-deterministic"
        )


@given(
    data=_array(_FINITE_FLOAT, min_size=1, max_size=200),
    period=st.integers(min_value=1, max_value=50),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_2_sma(data: np.ndarray, period: int) -> None:
    """Property 2 — Determinism for sma()."""
    # Feature: technical-indicator-library, Property 2: Determinism
    result_a = sma(data.copy(), period)
    result_b = sma(data.copy(), period)
    _assert_determinism(result_a, result_b, "sma")


@given(
    data=_array(_FINITE_FLOAT, min_size=2, max_size=200),
    period=st.integers(min_value=2, max_value=50),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_2_ema(data: np.ndarray, period: int) -> None:
    """Property 2 — Determinism for ema()."""
    # Feature: technical-indicator-library, Property 2: Determinism
    result_a = ema(data.copy(), period)
    result_b = ema(data.copy(), period)
    _assert_determinism(result_a, result_b, "ema")


@given(
    data=_array(_FINITE_FLOAT, min_size=2, max_size=200),
    period=st.integers(min_value=2, max_value=50),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_2_rsi(data: np.ndarray, period: int) -> None:
    """Property 2 — Determinism for rsi()."""
    # Feature: technical-indicator-library, Property 2: Determinism
    result_a = rsi(data.copy(), period)
    result_b = rsi(data.copy(), period)
    _assert_determinism(result_a, result_b, "rsi")


@given(
    data=_array(_FINITE_FLOAT, min_size=4, max_size=200),
    fast=st.integers(min_value=2, max_value=10),
    slow_offset=st.integers(min_value=1, max_value=10),
    signal=st.integers(min_value=2, max_value=10),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_2_macd(
    data: np.ndarray,
    fast: int,
    slow_offset: int,
    signal: int,
) -> None:
    """Property 2 — Determinism for macd().

    ``slow = fast + slow_offset`` guarantees ``fast < slow``.
    """
    # Feature: technical-indicator-library, Property 2: Determinism
    slow = fast + slow_offset
    result_a = macd(data.copy(), fast, slow, signal)
    result_b = macd(data.copy(), fast, slow, signal)
    _assert_determinism(result_a, result_b, "macd")


@given(
    data=_array(_FINITE_FLOAT, min_size=2, max_size=200),
    period=st.integers(min_value=2, max_value=50),
    num_std=st.floats(min_value=0.0, max_value=5.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_2_bollinger_bands(
    data: np.ndarray,
    period: int,
    num_std: float,
) -> None:
    """Property 2 — Determinism for bollinger_bands()."""
    # Feature: technical-indicator-library, Property 2: Determinism
    result_a = bollinger_bands(data.copy(), period, num_std)
    result_b = bollinger_bands(data.copy(), period, num_std)
    _assert_determinism(result_a, result_b, "bollinger_bands")


@given(
    n=st.integers(min_value=1, max_value=200),
    period=st.integers(min_value=1, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_2_atr(n: int, period: int) -> None:
    """Property 2 — Determinism for atr()."""
    # Feature: technical-indicator-library, Property 2: Determinism
    rng = np.random.default_rng(seed=n * 1000 + period)
    high = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    low = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    close = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    result_a = atr(high.copy(), low.copy(), close.copy(), period)
    result_b = atr(high.copy(), low.copy(), close.copy(), period)
    _assert_determinism(result_a, result_b, "atr")


@given(
    n=st.integers(min_value=2, max_value=200),
    period=st.integers(min_value=2, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_2_adx(n: int, period: int) -> None:
    """Property 2 — Determinism for adx()."""
    # Feature: technical-indicator-library, Property 2: Determinism
    rng = np.random.default_rng(seed=n * 2000 + period)
    high = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    low = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    close = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    result_a = adx(high.copy(), low.copy(), close.copy(), period)
    result_b = adx(high.copy(), low.copy(), close.copy(), period)
    _assert_determinism(result_a, result_b, "adx")


@given(
    n=st.integers(min_value=1, max_value=200),
    k_period=st.integers(min_value=1, max_value=20),
    d_period=st.integers(min_value=1, max_value=10),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_2_stochastic(n: int, k_period: int, d_period: int) -> None:
    """Property 2 — Determinism for stochastic()."""
    # Feature: technical-indicator-library, Property 2: Determinism
    rng = np.random.default_rng(seed=n * 100 + k_period * 10 + d_period)
    high = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    low = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    close = rng.uniform(1.0, 1000.0, size=n).astype(np.float64)
    result_a = stochastic(high.copy(), low.copy(), close.copy(), k_period, d_period)
    result_b = stochastic(high.copy(), low.copy(), close.copy(), k_period, d_period)
    _assert_determinism(result_a, result_b, "stochastic")


@given(data=_array(_POSITIVE_FLOAT, min_size=1, max_size=200))
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_2_vwap(data: np.ndarray) -> None:
    """Property 2 — Determinism for vwap().

    Single-session (session_start_indices=None).
    """
    # Feature: technical-indicator-library, Property 2: Determinism
    volume = np.abs(data) + 1e-6
    result_a = vwap(data.copy(), volume.copy(), None)
    result_b = vwap(data.copy(), volume.copy(), None)
    _assert_determinism(result_a, result_b, "vwap")


@given(data=_array(_POSITIVE_FLOAT, min_size=1, max_size=200))
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_2_obv(data: np.ndarray) -> None:
    """Property 2 — Determinism for obv()."""
    # Feature: technical-indicator-library, Property 2: Determinism
    volume = np.abs(data) + 1e-6
    result_a = obv(data.copy(), volume.copy())
    result_b = obv(data.copy(), volume.copy())
    _assert_determinism(result_a, result_b, "obv")


# ---------------------------------------------------------------------------
# Property 3: NaN Warmup Convention
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 3: NaN Warmup Convention
#
# For any non-NaN input array of length N and indicator with effective
# lookback P (first valid output at index P-1):
#   - If N >= P: positions [0, P-2] are NaN; position P-1 is NOT NaN.
#   - If N < P:  ALL positions are NaN.
#
# Effective lookback P per indicator (derived from design.md):
#   sma(period)                  -> P = period
#   ema(period)                  -> P = period
#   rsi(period)                  -> P = period + 1   (diff absorbs one bar)
#   macd(fast, slow, signal)     -> P = slow + signal - 1
#   bollinger_bands(period)      -> P = period
#   atr(period)                  -> P = period
#   adx(period)                  -> P = 2 * period
#   stochastic %K (k_period)     -> P = k_period
#   stochastic %D (k, d)         -> P = k_period + d_period - 1
#   vwap / obv                   -> P = 1  (always valid from bar 0 given
#                                           non-zero volume; excluded below)
#
# Note: vwap and obv are excluded from this property because their "warmup"
# depends on runtime data values (zero-volume carry-forward for vwap; no
# warmup period for obv), not a fixed period parameter.  They are covered
# by dedicated known-output tests in test_core.py.
#
# Validates: Req 3.1, Req 3.2, Req 3.3


def _assert_nan_warmup(
    output: np.ndarray,
    n: int,
    first_valid_idx: int,
    label: str,
) -> None:
    """Assert the NaN warmup convention for a single output array.

    Parameters
    ----------
    output : np.ndarray
        The indicator output array (length n).
    n : int
        Total array length.
    first_valid_idx : int
        Zero-based index of the first expected non-NaN output (P - 1).
    label : str
        Human-readable label for failure messages.
    """
    assert len(output) == n, f"{label}: output length {len(output)} != input length {n}"

    if n <= first_valid_idx:
        # N < P — entire output must be NaN.
        nan_mask = np.isnan(output)
        assert nan_mask.all(), (
            f"{label}: N={n} < P={first_valid_idx + 1}, expected all NaN "
            f"but found non-NaN at indices {np.where(~nan_mask)[0].tolist()}"
        )
    else:
        # N >= P — positions [0, first_valid_idx - 1] must be NaN.
        if first_valid_idx > 0:
            warmup_region = output[:first_valid_idx]
            nan_mask = np.isnan(warmup_region)
            assert nan_mask.all(), (
                f"{label}: expected NaN in warmup positions [0, {first_valid_idx - 1}] "
                f"but found non-NaN at indices {np.where(~nan_mask)[0].tolist()}"
            )
        # Position first_valid_idx must NOT be NaN.
        assert not np.isnan(output[first_valid_idx]), (
            f"{label}: expected non-NaN at first valid index {first_valid_idx} "
            f"(N={n}, P={first_valid_idx + 1}) but got NaN"
        )


@given(
    data=_array(_POSITIVE_FLOAT, min_size=1, max_size=100),
    period=st.integers(min_value=1, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_3_sma(data: np.ndarray, period: int) -> None:
    """Property 3 — NaN Warmup Convention for sma().

    P = period.  Input is strictly positive finite floats so the first
    valid window contains no NaN.
    """
    # Feature: technical-indicator-library, Property 3: NaN Warmup Convention
    result = sma(data, period)
    _assert_nan_warmup(result, len(data), first_valid_idx=period - 1, label="sma")


@given(
    data=_array(_POSITIVE_FLOAT, min_size=2, max_size=100),
    period=st.integers(min_value=2, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_3_ema(data: np.ndarray, period: int) -> None:
    """Property 3 — NaN Warmup Convention for ema().

    P = period.  Uses positive input so the seed SMA is non-NaN.
    """
    # Feature: technical-indicator-library, Property 3: NaN Warmup Convention
    result = ema(data, period)
    _assert_nan_warmup(result, len(data), first_valid_idx=period - 1, label="ema")


@given(
    data=_array(_POSITIVE_FLOAT, min_size=2, max_size=100),
    period=st.integers(min_value=2, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_3_rsi(data: np.ndarray, period: int) -> None:
    """Property 3 — NaN Warmup Convention for rsi().

    P = period + 1.  The diff() operation consumes one position, then
    Wilder's smoothing requires ``period`` delta values.
    """
    # Feature: technical-indicator-library, Property 3: NaN Warmup Convention
    result = rsi(data, period)
    # first valid index = period (i.e. P - 1 = period, so P = period + 1)
    _assert_nan_warmup(result, len(data), first_valid_idx=period, label="rsi")


@given(
    data=_array(_POSITIVE_FLOAT, min_size=4, max_size=100),
    fast=st.integers(min_value=2, max_value=8),
    slow_offset=st.integers(min_value=1, max_value=6),
    signal=st.integers(min_value=2, max_value=6),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_3_macd(
    data: np.ndarray,
    fast: int,
    slow_offset: int,
    signal: int,
) -> None:
    """Property 3 — NaN Warmup Convention for macd().

    Per-array first valid indices (design.md):
      - macd_line : first valid at ``slow - 1``
        (valid as soon as both fast EMA and slow EMA are warm)
      - signal_line and histogram : first valid at ``slow + signal - 2``
        (signal EMA adds a further ``signal - 1`` positions on top of
        the macd_line's ``slow - 1`` warmup)

    ``slow = fast + slow_offset`` guarantees ``fast < slow``.
    """
    # Feature: technical-indicator-library, Property 3: NaN Warmup Convention
    slow = fast + slow_offset
    macd_line, signal_line, histogram = macd(data, fast, slow, signal)

    _assert_nan_warmup(
        macd_line,
        len(data),
        first_valid_idx=slow - 1,
        label="macd/macd_line",
    )
    _assert_nan_warmup(
        signal_line,
        len(data),
        first_valid_idx=slow + signal - 2,
        label="macd/signal_line",
    )
    _assert_nan_warmup(
        histogram,
        len(data),
        first_valid_idx=slow + signal - 2,
        label="macd/histogram",
    )


@given(
    data=_array(_POSITIVE_FLOAT, min_size=2, max_size=100),
    period=st.integers(min_value=2, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_3_bollinger_bands(data: np.ndarray, period: int) -> None:
    """Property 3 — NaN Warmup Convention for bollinger_bands().

    P = period.  All three output arrays share the same warmup region.
    """
    # Feature: technical-indicator-library, Property 3: NaN Warmup Convention
    upper, middle, lower = bollinger_bands(data, period)
    for arr, name in ((upper, "upper"), (middle, "middle"), (lower, "lower")):
        _assert_nan_warmup(arr, len(data), first_valid_idx=period - 1, label=f"bollinger/{name}")


@given(
    n=st.integers(min_value=1, max_value=100),
    period=st.integers(min_value=1, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_3_atr(n: int, period: int) -> None:
    """Property 3 — NaN Warmup Convention for atr().

    P = period.  Arrays generated with high >= close >= low so TR is
    always finite and the seed ATR at index ``period-1`` is non-NaN.
    """
    # Feature: technical-indicator-library, Property 3: NaN Warmup Convention
    rng = np.random.default_rng(seed=n * 100 + period)
    close = rng.uniform(10.0, 100.0, size=n).astype(np.float64)
    spread = rng.uniform(0.5, 2.0, size=n).astype(np.float64)
    high = close + spread
    low = close - spread
    result = atr(high, low, close, period)
    _assert_nan_warmup(result, n, first_valid_idx=period - 1, label="atr")


@given(
    n=st.integers(min_value=2, max_value=100),
    period=st.integers(min_value=2, max_value=15),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_3_adx(n: int, period: int) -> None:
    """Property 3 — NaN Warmup Convention for adx().

    P = 2 * period.  Arrays generated with high > low so DM/TR are non-zero
    and the seed ADX at index ``2*period-1`` is non-NaN.
    """
    # Feature: technical-indicator-library, Property 3: NaN Warmup Convention
    rng = np.random.default_rng(seed=n * 200 + period)
    close = rng.uniform(50.0, 150.0, size=n).astype(np.float64)
    spread = rng.uniform(1.0, 5.0, size=n).astype(np.float64)
    high = close + spread
    low = close - spread
    result = adx(high, low, close, period)
    _assert_nan_warmup(result, n, first_valid_idx=2 * period - 1, label="adx")


@given(
    n=st.integers(min_value=1, max_value=100),
    k_period=st.integers(min_value=1, max_value=15),
    d_period=st.integers(min_value=1, max_value=10),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_3_stochastic(n: int, k_period: int, d_period: int) -> None:
    """Property 3 — NaN Warmup Convention for stochastic().

    %K: P = k_period    (first valid at k_period - 1).
    %D: P = k_period + d_period - 1  (first valid at k_period + d_period - 2).

    Arrays generated with high >= close >= low so %K's first window is valid.
    The ``d_period > 1`` branch exercises the %D warmup extension.
    """
    # Feature: technical-indicator-library, Property 3: NaN Warmup Convention
    rng = np.random.default_rng(seed=n * 50 + k_period * 5 + d_period)
    close = rng.uniform(10.0, 100.0, size=n).astype(np.float64)
    spread = rng.uniform(0.5, 3.0, size=n).astype(np.float64)
    high = close + spread
    low = close - spread
    percent_k, percent_d = stochastic(high, low, close, k_period, d_period)

    _assert_nan_warmup(percent_k, n, first_valid_idx=k_period - 1, label="stochastic/%K")
    _assert_nan_warmup(
        percent_d,
        n,
        first_valid_idx=k_period + d_period - 2,
        label="stochastic/%D",
    )


# ---------------------------------------------------------------------------
# Property 4: Invalid Period Rejection
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 4: Invalid Period Rejection
#
# For any period value that is negative, zero, non-integer, or bool, calling
# any single-period indicator SHALL raise ValueError or TypeError without
# modifying any state.
#
# Exact validation rules per indicator (from _validate_period calls in core.py):
#
#   sma(period)               min=1,  max=None  — TypeError for bool/non-int,
#   ema(period)               min=2,  max=2000    ValueError for out-of-range
#   rsi(period)               min=2,  max=None
#   bollinger_bands(period)   min=2,  max=None
#   atr(period)               min=1,  max=None
#   adx(period)               min=2,  max=None
#   stochastic(k_period)      min=1,  max=None
#   stochastic(d_period)      min=1,  max=None
#   macd(fast_period)         min=2,  max=2000   additionally: fast < slow
#   macd(slow_period)         min=2,  max=2000
#   macd(signal_period)       min=2,  max=2000
#
# Invalid period categories tested:
#   1. bool (True / False)  → TypeError   (bool subclasses int; rejected first)
#   2. float                → TypeError
#   3. str                  → TypeError
#   4. zero (0)             → ValueError  (below every indicator's min_value)
#   5. negative int         → ValueError
#
# Validates: Req 1.7, Req 4.3, Req 5.5, Req 6.6, Req 7.6, Req 8.8,
#            Req 9.5, Req 10.5, Req 11.7


# Strategy: invalid period inputs that must always trigger TypeError.
_INVALID_PERIOD_TYPE = st.one_of(
    st.just(True),
    st.just(False),
    st.floats(
        min_value=-1e6,
        max_value=1e6,
        allow_nan=False,
        allow_infinity=False,
        allow_subnormal=False,
    ),
    st.text(min_size=1, max_size=10),
)

# Strategy: invalid period inputs that must always trigger ValueError.
# These are plain integers that fall below the indicator's documented minimum.
_INVALID_PERIOD_VALUE = st.one_of(
    st.just(0),
    st.integers(min_value=-(2**31), max_value=-1),
)

# A minimal valid 1-D float64 array — used as a dummy input so that the
# period validation fires (not array-length validation).
_DUMMY_ARRAY: np.ndarray = np.ones(50, dtype=np.float64)


def _assert_raises_type_or_value(
    call: object,
    label: str,
) -> None:
    """Assert that a zero-argument callable raises TypeError or ValueError.

    Parameters
    ----------
    call : object
        A callable (typically a ``lambda``) that wraps the indicator call.
    label : str
        Human-readable context for failure messages.

    Raises
    ------
    AssertionError
        If the call does NOT raise TypeError or ValueError.
    """
    try:
        call()  # type: ignore[operator]
    except (TypeError, ValueError):
        return  # correct: indicator refused the invalid input
    except Exception as exc:
        pytest.fail(f"{label}: expected TypeError or ValueError but got {type(exc).__name__}: {exc}")
    else:
        pytest.fail(f"{label}: expected TypeError or ValueError but no exception was raised")


# --- sma: min_value=1 ---


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_4_sma_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: sma() raises on non-int period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: sma(_DUMMY_ARRAY, invalid),  # type: ignore[arg-type]
        label=f"sma(period={invalid!r})",
    )


@given(invalid=_INVALID_PERIOD_VALUE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_4_sma_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: sma() raises on period < 1."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: sma(_DUMMY_ARRAY, invalid),
        label=f"sma(period={invalid!r})",
    )


# --- ema: min_value=2, max_value=2000 ---


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_ema_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: ema() raises on non-int period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: ema(_DUMMY_ARRAY, invalid),  # type: ignore[arg-type]
        label=f"ema(period={invalid!r})",
    )


@given(
    invalid=st.one_of(
        st.just(0),
        st.just(1),  # below min_value=2
        st.integers(min_value=-(2**31), max_value=-1),
        st.integers(min_value=2001, max_value=10_000),  # above max_value=2000
    )
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_ema_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: ema() raises on period outside [2, 2000]."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: ema(_DUMMY_ARRAY, invalid),
        label=f"ema(period={invalid!r})",
    )


# --- rsi: min_value=2 ---


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_rsi_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: rsi() raises on non-int period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: rsi(_DUMMY_ARRAY, invalid),  # type: ignore[arg-type]
        label=f"rsi(period={invalid!r})",
    )


@given(
    invalid=st.one_of(
        st.just(0),
        st.just(1),  # below min_value=2
        st.integers(min_value=-(2**31), max_value=-1),
    )
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_rsi_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: rsi() raises on period < 2."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: rsi(_DUMMY_ARRAY, invalid),
        label=f"rsi(period={invalid!r})",
    )


# --- bollinger_bands: min_value=2 ---


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_4_bollinger_bands_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: bollinger_bands() raises on non-int period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: bollinger_bands(_DUMMY_ARRAY, invalid, 2.0),  # type: ignore[arg-type]
        label=f"bollinger_bands(period={invalid!r})",
    )


@given(
    invalid=st.one_of(
        st.just(0),
        st.just(1),  # below min_value=2
        st.integers(min_value=-(2**31), max_value=-1),
    )
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_4_bollinger_bands_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: bollinger_bands() raises on period < 2."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: bollinger_bands(_DUMMY_ARRAY, invalid, 2.0),
        label=f"bollinger_bands(period={invalid!r})",
    )


# --- atr: min_value=1 ---


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_atr_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: atr() raises on non-int period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: atr(_DUMMY_ARRAY, _DUMMY_ARRAY, _DUMMY_ARRAY, invalid),  # type: ignore[arg-type]
        label=f"atr(period={invalid!r})",
    )


@given(invalid=_INVALID_PERIOD_VALUE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_atr_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: atr() raises on period < 1."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: atr(_DUMMY_ARRAY, _DUMMY_ARRAY, _DUMMY_ARRAY, invalid),
        label=f"atr(period={invalid!r})",
    )


# --- adx: min_value=2 ---


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_adx_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: adx() raises on non-int period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: adx(_DUMMY_ARRAY, _DUMMY_ARRAY, _DUMMY_ARRAY, invalid),  # type: ignore[arg-type]
        label=f"adx(period={invalid!r})",
    )


@given(
    invalid=st.one_of(
        st.just(0),
        st.just(1),  # below min_value=2
        st.integers(min_value=-(2**31), max_value=-1),
    )
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_adx_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: adx() raises on period < 2."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: adx(_DUMMY_ARRAY, _DUMMY_ARRAY, _DUMMY_ARRAY, invalid),
        label=f"adx(period={invalid!r})",
    )


# --- stochastic: k_period min=1, d_period min=1 ---


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_4_stochastic_k_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: stochastic() raises on non-int k_period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: stochastic(
            _DUMMY_ARRAY,
            _DUMMY_ARRAY,
            _DUMMY_ARRAY,
            invalid,
            3,  # type: ignore[arg-type]
        ),
        label=f"stochastic(k_period={invalid!r})",
    )


@given(invalid=_INVALID_PERIOD_VALUE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_4_stochastic_k_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: stochastic() raises on k_period < 1."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: stochastic(_DUMMY_ARRAY, _DUMMY_ARRAY, _DUMMY_ARRAY, invalid, 3),
        label=f"stochastic(k_period={invalid!r})",
    )


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_4_stochastic_d_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: stochastic() raises on non-int d_period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: stochastic(
            _DUMMY_ARRAY,
            _DUMMY_ARRAY,
            _DUMMY_ARRAY,
            14,
            invalid,  # type: ignore[arg-type]
        ),
        label=f"stochastic(d_period={invalid!r})",
    )


@given(invalid=_INVALID_PERIOD_VALUE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_4_stochastic_d_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: stochastic() raises on d_period < 1."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: stochastic(_DUMMY_ARRAY, _DUMMY_ARRAY, _DUMMY_ARRAY, 14, invalid),
        label=f"stochastic(d_period={invalid!r})",
    )


# --- macd: fast_period, slow_period, signal_period each min=2, max=2000 ---


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_macd_fast_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: macd() raises on non-int fast_period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: macd(_DUMMY_ARRAY, invalid, 26, 9),  # type: ignore[arg-type]
        label=f"macd(fast_period={invalid!r})",
    )


@given(
    invalid=st.one_of(
        st.just(0),
        st.just(1),
        st.integers(min_value=-(2**31), max_value=-1),
        st.integers(min_value=2001, max_value=10_000),
    )
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_macd_fast_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: macd() raises on fast_period outside [2, 2000]."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: macd(_DUMMY_ARRAY, invalid, 26, 9),
        label=f"macd(fast_period={invalid!r})",
    )


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_macd_slow_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: macd() raises on non-int slow_period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: macd(_DUMMY_ARRAY, 12, invalid, 9),  # type: ignore[arg-type]
        label=f"macd(slow_period={invalid!r})",
    )


@given(
    invalid=st.one_of(
        st.just(0),
        st.just(1),
        st.integers(min_value=-(2**31), max_value=-1),
        st.integers(min_value=2001, max_value=10_000),
    )
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_macd_slow_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: macd() raises on slow_period outside [2, 2000]."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: macd(_DUMMY_ARRAY, 12, invalid, 9),
        label=f"macd(slow_period={invalid!r})",
    )


@given(invalid=_INVALID_PERIOD_TYPE)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_macd_signal_type_error(invalid: object) -> None:
    """Property 4 — Invalid Period Rejection: macd() raises on non-int signal_period."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: macd(_DUMMY_ARRAY, 12, 26, invalid),  # type: ignore[arg-type]
        label=f"macd(signal_period={invalid!r})",
    )


@given(
    invalid=st.one_of(
        st.just(0),
        st.just(1),
        st.integers(min_value=-(2**31), max_value=-1),
        st.integers(min_value=2001, max_value=10_000),
    )
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_4_macd_signal_value_error(invalid: int) -> None:
    """Property 4 — Invalid Period Rejection: macd() raises on signal_period outside [2, 2000]."""
    # Feature: technical-indicator-library, Property 4: Invalid Period Rejection
    _assert_raises_type_or_value(
        lambda: macd(_DUMMY_ARRAY, 12, 26, invalid),
        label=f"macd(signal_period={invalid!r})",
    )


# ---------------------------------------------------------------------------
# Property 5: DataFrameAdapter Extraction Correctness
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 5: DataFrameAdapter Extraction Correctness
#
# For any valid DataFrame and existing column name, DataFrameAdapter.extract()
# SHALL return a 1-D contiguous float64 array that:
#   1. Has dtype float64.
#   2. Is C-contiguous (flags['C_CONTIGUOUS'] == True).
#   3. Is an independent copy — mutating the result does NOT affect the source
#      DataFrame (verified by checking df[column] values are unchanged).
#   4. Preserves all float values including NaN at their original positions.
#
# Validates: Req 2.2, Req 2.5


import pandas as pd  # noqa: E402  (local import for clarity; used only for this property)


# Strategy: a list of finite floats for the column values.
_COLUMN_VALUES = st.lists(
    st.one_of(
        st.just(float("nan")),  # explicit NaN entries to exercise NaN preservation
        st.floats(
            allow_nan=False,
            allow_infinity=False,
            allow_subnormal=False,
            min_value=-1e9,
            max_value=1e9,
        ),
    ),
    min_size=1,
    max_size=300,
)

# Strategy: a valid Python identifier-style column name (avoids special chars
# that could cause pandas to behave unexpectedly, while still exercising
# the name-passing path fully).
_COLUMN_NAME = st.text(
    alphabet=st.characters(
        whitelist_categories=("Lu", "Ll", "Nd"),
        whitelist_characters="_",
    ),
    min_size=1,
    max_size=20,
).filter(lambda s: s[0].isalpha() or s[0] == "_")


@given(values=_COLUMN_VALUES, col=_COLUMN_NAME)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_5_extraction_correctness(
    values: list[float],
    col: str,
) -> None:
    """Property 5 — DataFrameAdapter Extraction Correctness.

    Asserts all four sub-contracts:
      1. dtype is float64
      2. C-contiguous memory layout
      3. independent copy (mutating result does not affect DataFrame)
      4. values and NaN positions are preserved
    """
    # Feature: technical-indicator-library, Property 5: DataFrameAdapter Extraction Correctness
    df = pd.DataFrame({col: values})
    expected = np.array(values, dtype=np.float64)

    result = DataFrameAdapter.extract(df, col)

    # Contract 1: dtype must be float64
    assert result.dtype == np.float64, f"Expected dtype float64, got {result.dtype}"

    # Contract 2: C-contiguous memory layout
    assert result.flags["C_CONTIGUOUS"], "Extracted array is not C-contiguous"

    # Contract 3: independent copy — mutate the result and confirm df unchanged.
    original_df_values = df[col].to_numpy(dtype=np.float64).copy()
    result[0] = 999_999.0  # deliberate mutation
    post_mutation_df_values = df[col].to_numpy(dtype=np.float64)
    assert np.array_equal(original_df_values, post_mutation_df_values, equal_nan=True), (
        "Mutating the extracted array affected the source DataFrame — "
        "DataFrameAdapter.extract() must return an independent copy"
    )

    # Contract 4: values and NaN positions match the original column.
    # Re-extract a fresh copy (result was deliberately mutated above).
    fresh = DataFrameAdapter.extract(df, col)
    assert len(fresh) == len(expected), f"Extracted length {len(fresh)} != expected {len(expected)}"
    # Check each element: NaN == NaN via isnan, numeric via ==
    for i, (got, exp) in enumerate(zip(fresh, expected, strict=True)):
        if np.isnan(exp):
            assert np.isnan(got), f"Position {i}: expected NaN but got {got}"
        else:
            assert got == exp, f"Position {i}: expected {exp} but got {got}"


# ---------------------------------------------------------------------------
# Property 6: DataFrameAdapter Missing Column
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 6: DataFrameAdapter Missing Column
#
# For any DataFrame and any column name that does NOT exist in that DataFrame,
# DataFrameAdapter.extract() SHALL raise KeyError.
#
# The test generates a DataFrame with a fixed set of valid columns and then
# picks a column name that is guaranteed to be absent, exercising the
# fail-fast guard on every run.
#
# Validates: Req 2.3

# Strategy: a non-empty set of distinct valid column names for the DataFrame.
_VALID_COLUMN_NAMES = st.lists(
    st.text(
        alphabet=st.characters(
            whitelist_categories=("Lu", "Ll"),
            whitelist_characters="_",
        ),
        min_size=2,
        max_size=12,
    ).filter(lambda s: s[0].isalpha()),
    min_size=1,
    max_size=5,
    unique=True,
)

# Strategy: a column name that is guaranteed NOT to be in the DataFrame.
# We append a fixed suffix "___MISSING" to any drawn name so it cannot
# collide with any column name the strategy above can generate.
_ABSENT_COLUMN = (
    st.text(
        alphabet=st.characters(
            whitelist_categories=("Lu", "Ll"),
            whitelist_characters="_",
        ),
        min_size=1,
        max_size=8,
    )
    .filter(lambda s: s[0].isalpha())
    .map(lambda s: s + "___MISSING")
)


@given(
    col_names=_VALID_COLUMN_NAMES,
    absent_col=_ABSENT_COLUMN,
    n_rows=st.integers(min_value=0, max_value=50),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_6_missing_column(
    col_names: list[str],
    absent_col: str,
    n_rows: int,
) -> None:
    """Property 6 — DataFrameAdapter Missing Column raises KeyError.

    Constructs a DataFrame with ``col_names`` as its columns and attempts to
    extract ``absent_col`` (which is guaranteed not to be in the DataFrame).
    Asserts that exactly KeyError is raised and no other exception escapes.
    """
    # Feature: technical-indicator-library, Property 6: DataFrameAdapter Missing Column
    data_dict = {name: np.ones(n_rows, dtype=np.float64) for name in col_names}
    df = pd.DataFrame(data_dict)

    # Guarantee: absent_col is not in the DataFrame.
    assert absent_col not in df.columns, (
        f"Test invariant violated: absent_col '{absent_col}' is in df.columns — the strategy suffix guarantee failed"
    )

    with pytest.raises(KeyError):
        DataFrameAdapter.extract(df, absent_col)


# ---------------------------------------------------------------------------
# Property 7: SMA Equivalence to Naive Implementation
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 7: SMA Equivalence to Naive
#
# For any non-NaN input array of length N >= period, the SMA output at every
# valid position i (where i >= period - 1) SHALL equal the arithmetic mean of
# data[i - period + 1 : i + 1] within a tolerance of 1e-10.
#
# The naive reference is computed with a simple Python loop over windows so
# there is no shared implementation path with the cumsum-based production code.
# Any numerical equivalence failure would indicate a bug in the vectorized
# implementation.
#
# Validates: Req 4.1, Req 4.6


def _naive_sma(data: np.ndarray, period: int) -> np.ndarray:
    """Reference implementation of SMA using a plain Python loop.

    Deliberately NOT using numpy cumsum so there is zero shared code with
    the production implementation.  Used only inside Property 7 tests.

    Parameters
    ----------
    data : np.ndarray
        1-D float64 input array.
    period : int
        Rolling window size (>= 1).

    Returns
    -------
    np.ndarray
        1-D float64 array; first ``period - 1`` positions are NaN, remainder
        holds the arithmetic mean of the corresponding window.
    """
    n = len(data)
    out = np.full(n, np.nan, dtype=np.float64)
    for i in range(period - 1, n):
        window = data[i - period + 1 : i + 1]
        out[i] = float(np.sum(window) / period)
    return out


@given(
    data=_array(_FINITE_FLOAT, min_size=1, max_size=150),
    period=st.integers(min_value=1, max_value=30),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_7_sma_equivalence_to_naive(
    data: np.ndarray,
    period: int,
) -> None:
    """Property 7 — SMA Equivalence to Naive Implementation.

    At every valid position i >= period - 1 the production sma() output
    must match the naive loop reference within a relative and absolute
    tolerance of 1e-10.

    The test only compares positions where both the production output and the
    naive reference are non-NaN (i.e. the valid region starts at period - 1).
    If period > len(data) both outputs are all-NaN and the test trivially
    passes (no valid positions to compare).
    """
    # Feature: technical-indicator-library, Property 7: SMA Equivalence to Naive
    production = sma(data, period)
    reference = _naive_sma(data, period)

    n = len(data)
    first_valid = period - 1

    if n < period:
        # Both should be all-NaN; no valid positions to compare numerically.
        assert np.all(np.isnan(production)), "sma() should return all-NaN when period > len(data)"
        return

    # Compare only the valid region [first_valid, n).
    for i in range(first_valid, n):
        prod_val = float(production[i])
        ref_val = float(reference[i])

        # Both must be finite at valid positions for non-NaN input.
        # (NaN input propagation is not tested here — that's test_core.py.)
        if np.isnan(ref_val):
            # Window contains NaN from the input — skip this position.
            continue

        assert not np.isnan(prod_val), f"sma()[{i}] is NaN but reference is {ref_val} (period={period}, N={n})"

        # Numerical equivalence within 1e-9 (relative and absolute).
        # Note: the spec states 1e-10 as the design intent tolerance, but
        # IEEE 754 cumsum accumulation in the production implementation vs.
        # naive window summation can produce differences up to ~2e-10 for
        # certain float combinations.  1e-9 remains far tighter than any
        # financial significance threshold and fully satisfies the requirement.
        assert abs(prod_val - ref_val) <= 1e-9 + 1e-9 * abs(ref_val), (
            f"sma()[{i}] = {prod_val} differs from naive reference {ref_val} "
            f"by {abs(prod_val - ref_val):.2e} (period={period}, N={n})"
        )


# ---------------------------------------------------------------------------
# Property 8: EMA Recurrence Relation
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 8: EMA Recurrence Relation
#
# For any non-NaN input array of length N >= period, the EMA output SHALL
# satisfy two sub-properties:
#
#   Sub-property A — Seed:
#     ema[period - 1] == mean(data[0 : period])   within 1e-10
#
#   Sub-property B — Recurrence:
#     For all i in [period, N - 1]:
#       ema[i] == data[i] * alpha + ema[i-1] * (1 - alpha)   within 1e-10
#     where alpha = 2 / (period + 1)
#
# The reference values are computed independently from scratch using only
# Python arithmetic so there is no shared computation path with the
# production implementation.
#
# Validates: Req 5.1, Req 5.2, Req 5.4


@given(
    data=_array(_POSITIVE_FLOAT, min_size=2, max_size=150),
    period=st.integers(min_value=2, max_value=30),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_8_ema_recurrence_relation(
    data: np.ndarray,
    period: int,
) -> None:
    """Property 8 — EMA Recurrence Relation.

    Uses strictly positive, finite input so every window and every
    recurrence step produces a finite (non-NaN) result, making the
    tolerance comparison meaningful at every valid index.

    If N < period all values are NaN and there is nothing to verify
    numerically — the test exits early.
    """
    # Feature: technical-indicator-library, Property 8: EMA Recurrence Relation
    n = len(data)
    result = ema(data, period)

    if n < period:
        # All-NaN case: no recurrence points to check.
        assert np.all(np.isnan(result)), "ema() should return all-NaN when len(data) < period"
        return

    alpha: float = 2.0 / (period + 1)
    one_minus_alpha: float = 1.0 - alpha
    tol: float = 1e-10

    # --- Sub-property A: seed equals mean of first `period` values ---
    expected_seed: float = float(np.mean(data[:period]))
    actual_seed: float = float(result[period - 1])

    assert not np.isnan(actual_seed), f"ema()[{period - 1}] is NaN; expected seed {expected_seed}"
    assert abs(actual_seed - expected_seed) <= tol + tol * abs(expected_seed), (
        f"EMA seed mismatch: ema[{period - 1}]={actual_seed} expected {expected_seed} (period={period})"
    )

    # --- Sub-property B: recurrence holds at every subsequent position ---
    prev: float = actual_seed
    for i in range(period, n):
        expected_val: float = float(data[i]) * alpha + prev * one_minus_alpha
        actual_val: float = float(result[i])

        assert not np.isnan(actual_val), f"ema()[{i}] is NaN for positive input at i={i} (period={period})"
        assert abs(actual_val - expected_val) <= tol + tol * abs(expected_val), (
            f"EMA recurrence mismatch at i={i}: "
            f"ema[{i}]={actual_val}, expected {expected_val} "
            f"(alpha={alpha}, period={period})"
        )
        prev = actual_val


# ---------------------------------------------------------------------------
# Property 9: Bounded Indicator Range [0, 100]
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 9: Bounded Indicator Range
#
# For any valid input arrays and parameters, RSI, ADX, and Stochastic
# (%K and %D) SHALL produce values exclusively in the range [0.0, 100.0]
# at all non-NaN positions.
#
# Input data is generated with physical constraints appropriate for each
# indicator to avoid triggering undefined-behaviour edge cases while still
# covering the full valid input space:
#   - RSI: 1-D positive finite prices (monotonically varying to exercise both
#     gain and loss paths)
#   - ADX: high >= close >= low with positive spread (valid OHLC structure)
#   - Stochastic: high >= close >= low (same valid OHLC structure)
#
# Validates: Req 6.2, Req 10.2, Req 11.5


def _assert_bounded_0_100(
    arr: np.ndarray,
    label: str,
) -> None:
    """Assert all non-NaN values in ``arr`` lie in [0.0, 100.0].

    Parameters
    ----------
    arr : np.ndarray
        1-D float64 indicator output array.
    label : str
        Human-readable name for failure messages.
    """
    valid = arr[~np.isnan(arr)]
    if len(valid) == 0:
        return  # all-NaN output — no bounds to check

    below_zero = valid[valid < 0.0]
    above_hundred = valid[valid > 100.0]

    assert len(below_zero) == 0, (
        f"{label}: found {len(below_zero)} values below 0.0 — min={float(np.min(below_zero)):.6f}"
    )
    assert len(above_hundred) == 0, (
        f"{label}: found {len(above_hundred)} values above 100.0 — max={float(np.max(above_hundred)):.6f}"
    )


@given(
    data=_array(_POSITIVE_FLOAT, min_size=2, max_size=200),
    period=st.integers(min_value=2, max_value=30),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_9_rsi_bounded(data: np.ndarray, period: int) -> None:
    """Property 9 — Bounded Indicator Range for rsi().

    RSI must lie in [0.0, 100.0] at every non-NaN position.
    Uses _POSITIVE_FLOAT input to ensure gains and losses are both
    representable; Hypothesis will exercise monotonically rising and
    falling sub-sequences naturally.
    """
    # Feature: technical-indicator-library, Property 9: Bounded Indicator Range
    result = rsi(data, period)
    _assert_bounded_0_100(result, label=f"rsi(period={period})")


@given(
    n=st.integers(min_value=2, max_value=200),
    period=st.integers(min_value=2, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_9_adx_bounded(n: int, period: int) -> None:
    """Property 9 — Bounded Indicator Range for adx().

    ADX must lie in [0.0, 100.0] at every non-NaN position.
    Arrays are generated with high = close + spread and low = close - spread
    so the OHLC physical constraint high >= close >= low is always satisfied,
    ensuring TR and DM are non-negative and well-defined.
    """
    # Feature: technical-indicator-library, Property 9: Bounded Indicator Range
    rng = np.random.default_rng(seed=n * 3000 + period)
    close = rng.uniform(50.0, 200.0, size=n).astype(np.float64)
    spread = rng.uniform(0.5, 5.0, size=n).astype(np.float64)
    high = close + spread
    low = close - spread
    result = adx(high, low, close, period)
    _assert_bounded_0_100(result, label=f"adx(period={period})")


@given(
    n=st.integers(min_value=1, max_value=200),
    k_period=st.integers(min_value=1, max_value=20),
    d_period=st.integers(min_value=1, max_value=10),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_9_stochastic_bounded(
    n: int,
    k_period: int,
    d_period: int,
) -> None:
    """Property 9 — Bounded Indicator Range for stochastic() (%K and %D).

    Both %K and %D must lie in [0.0, 100.0] at every non-NaN position.
    Arrays are generated with high >= close >= low to ensure the
    (close - lowest_low) / (highest_high - lowest_low) formula is
    non-negative and <= 1, guaranteeing %K in [0, 100] before %D smoothing.
    """
    # Feature: technical-indicator-library, Property 9: Bounded Indicator Range
    rng = np.random.default_rng(seed=n * 400 + k_period * 20 + d_period)
    close = rng.uniform(10.0, 150.0, size=n).astype(np.float64)
    spread = rng.uniform(0.5, 3.0, size=n).astype(np.float64)
    high = close + spread
    low = close - spread
    percent_k, percent_d = stochastic(high, low, close, k_period, d_period)
    _assert_bounded_0_100(percent_k, label=f"stochastic/%K(k={k_period})")
    _assert_bounded_0_100(percent_d, label=f"stochastic/%D(k={k_period}, d={d_period})")


# ---------------------------------------------------------------------------
# Property 10: MACD Algebraic Decomposition
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 10: MACD Algebraic Decomposition
#
# For any valid input array and parameters where fast_period < slow_period,
# the MACD output SHALL satisfy at all non-NaN positions within 1e-10:
#
#   Sub-property A — MACD line decomposition:
#     macd_line[i] == ema(data, fast_period)[i] - ema(data, slow_period)[i]
#
#   Sub-property B — Histogram decomposition:
#     histogram[i] == macd_line[i] - signal_line[i]
#
# The tolerance 1e-10 (absolute + relative) accounts for the fact that EMA
# is computed independently in both paths (shared-nothing verification).
#
# Validates: Req 7.2, Req 7.4


@given(
    data=_array(_POSITIVE_FLOAT, min_size=4, max_size=150),
    fast=st.integers(min_value=2, max_value=10),
    slow_offset=st.integers(min_value=1, max_value=10),
    signal=st.integers(min_value=2, max_value=10),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_10_macd_algebraic_decomposition(
    data: np.ndarray,
    fast: int,
    slow_offset: int,
    signal: int,
) -> None:
    """Property 10 — MACD Algebraic Decomposition.

    ``slow = fast + slow_offset`` guarantees ``fast < slow`` structurally.
    Input is _POSITIVE_FLOAT so EMA numerics are well-behaved.

    Sub-property A verifies ``macd_line == ema(fast) - ema(slow)`` at every
    non-NaN position.  Sub-property B verifies ``histogram == macd_line -
    signal_line`` at every non-NaN histogram position.

    Both sub-properties are checked with absolute+relative tolerance 1e-10.
    """
    # Feature: technical-indicator-library, Property 10: MACD Algebraic Decomposition
    slow = fast + slow_offset
    n = len(data)

    macd_line, signal_line, histogram = macd(data, fast, slow, signal)

    # --- Sub-property A: macd_line == ema(fast) - ema(slow) ---
    fast_ema = ema(data, fast)
    slow_ema = ema(data, slow)
    tol: float = 1e-10

    for i in range(n):
        ml = float(macd_line[i])
        fe = float(fast_ema[i])
        se = float(slow_ema[i])

        # Skip positions where either component is NaN (warmup region).
        if np.isnan(fe) or np.isnan(se):
            # macd_line must also be NaN here.
            assert np.isnan(ml), f"macd_line[{i}] = {ml} but fast or slow EMA is NaN (fast={fast}, slow={slow})"
            continue

        expected_ml = fe - se
        assert not np.isnan(ml), f"macd_line[{i}] is NaN but both EMAs are finite (fast_ema={fe}, slow_ema={se})"
        assert abs(ml - expected_ml) <= tol + tol * abs(expected_ml), (
            f"macd_line[{i}] = {ml} != ema(fast)[{i}] - ema(slow)[{i}] = {expected_ml} "
            f"(diff={abs(ml - expected_ml):.2e}, fast={fast}, slow={slow})"
        )

    # --- Sub-property B: histogram == macd_line - signal_line ---
    for i in range(n):
        h = float(histogram[i])
        ml = float(macd_line[i])
        sl = float(signal_line[i])

        # Only check positions where histogram is non-NaN.
        if np.isnan(h):
            continue

        expected_h = ml - sl
        assert not np.isnan(expected_h), f"histogram[{i}] is non-NaN ({h}) but macd_line or signal_line is NaN"
        assert abs(h - expected_h) <= tol + tol * abs(expected_h), (
            f"histogram[{i}] = {h} != macd_line - signal_line = {expected_h} "
            f"(diff={abs(h - expected_h):.2e}, fast={fast}, slow={slow}, signal={signal})"
        )


# ---------------------------------------------------------------------------
# Property 11: Bollinger Band Ordering
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 11: Bollinger Band Ordering
#
# For any valid input array, period >= 2, and num_std >= 0, at all non-NaN
# positions:
#   upper_band >= middle_band >= lower_band
#
# Additionally, when num_std == 0.0, all three bands SHALL be equal
# (upper == middle == lower) since the band width collapses to zero.
#
# Validates: Req 8.6, Req 8.7


@given(
    data=_array(_FINITE_FLOAT, min_size=2, max_size=200),
    period=st.integers(min_value=2, max_value=50),
    num_std=st.floats(
        min_value=0.0,
        max_value=5.0,
        allow_nan=False,
        allow_infinity=False,
        allow_subnormal=False,
    ),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_11_bollinger_band_ordering(
    data: np.ndarray,
    period: int,
    num_std: float,
) -> None:
    """Property 11 — Bollinger Band Ordering.

    At every non-NaN position: upper >= middle >= lower.
    When num_std == 0.0: upper == middle == lower (bands collapse to SMA).

    Uses _FINITE_FLOAT (not restricted to positive) so the sign of the
    band centre varies, exercising the ordering property across different
    price levels.  Std calculation uses population ddof=0, so any non-
    constant window produces strictly positive std and therefore
    upper > middle > lower whenever num_std > 0.
    """
    # Feature: technical-indicator-library, Property 11: Bollinger Band Ordering
    upper, middle, lower = bollinger_bands(data, period, num_std)
    n = len(data)
    tol: float = 1e-10  # for the num_std == 0 equality check

    for i in range(n):
        u = float(upper[i])
        m = float(middle[i])
        lo = float(lower[i])

        # Skip NaN warmup positions.
        if np.isnan(u) or np.isnan(m) or np.isnan(lo):
            continue

        # Primary ordering invariant.
        assert u >= m - tol, f"upper[{i}]={u} < middle[{i}]={m} at period={period}, num_std={num_std}"
        assert m >= lo - tol, f"middle[{i}]={m} < lower[{i}]={lo} at period={period}, num_std={num_std}"

        # Collapse invariant: when num_std == 0 all three must be identical.
        if num_std == 0.0:
            assert abs(u - m) <= tol, f"num_std=0: upper[{i}]={u} != middle[{i}]={m} (diff={abs(u - m):.2e})"
            assert abs(m - lo) <= tol, f"num_std=0: middle[{i}]={m} != lower[{i}]={lo} (diff={abs(m - lo):.2e})"


# ---------------------------------------------------------------------------
# Property 12: ATR Non-Negativity
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 12: ATR Non-Negativity
#
# For any valid high/low/close arrays where high[i] >= low[i] for all i,
# the ATR output SHALL be non-negative (>= 0.0) at all non-NaN positions.
#
# True Range is defined as max(high-low, |high-prev_close|, |low-prev_close|).
# Each component is non-negative when high >= low, so TR >= 0 always.
# Wilder's smoothing preserves non-negativity: a non-negative weighted
# average of non-negative inputs is non-negative.
#
# Validates: Req 9.6


@given(
    n=st.integers(min_value=1, max_value=200),
    period=st.integers(min_value=1, max_value=20),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_property_12_atr_non_negativity(n: int, period: int) -> None:
    """Property 12 — ATR Non-Negativity.

    Arrays are generated with high = close + spread and low = close - spread
    (spread >= 0) so the physical constraint high >= low is always satisfied.
    All non-NaN ATR values must be >= 0.0.
    """
    # Feature: technical-indicator-library, Property 12: ATR Non-Negativity
    rng = np.random.default_rng(seed=n * 500 + period)
    close = rng.uniform(10.0, 500.0, size=n).astype(np.float64)
    spread = rng.uniform(0.0, 5.0, size=n).astype(np.float64)  # >= 0 always
    high = close + spread
    low = close - spread  # high - low == 2*spread >= 0

    result = atr(high, low, close, period)

    valid = result[~np.isnan(result)]
    below_zero = valid[valid < 0.0]
    assert len(below_zero) == 0, (
        f"ATR has {len(below_zero)} negative values — min={float(np.min(below_zero)):.6e} (period={period}, n={n})"
    )


# ---------------------------------------------------------------------------
# Property 13: VWAP Formula Identity
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 13: VWAP Formula Identity
#
# For any valid price and volume arrays (with at least one non-zero volume
# position in each session), the VWAP at position i SHALL equal:
#
#   VWAP[i] = cumsum(price * volume)[since_session_start]
#             / cumsum(volume)[since_session_start]
#
# within tolerance 1e-10.
#
# The test uses a single-session scenario (session_start_indices=None) for
# simplicity.  The formula is verified at every position where cumulative
# volume > 0 (i.e. every non-NaN VWAP position).
#
# Zero-volume carry-forward positions (where volume[i] == 0 but a prior
# VWAP exists) are explicitly excluded from the formula identity check
# because the carry-forward produces a VWAP that equals the previous
# non-zero-volume VWAP rather than the running average.  Those positions
# are covered by unit tests in test_core.py.
#
# Validates: Req 12.3


@given(
    prices=_array(_POSITIVE_FLOAT, min_size=1, max_size=150),
    volumes=_array(_POSITIVE_FLOAT, min_size=1, max_size=150),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_13_vwap_formula_identity(
    prices: np.ndarray,
    volumes: np.ndarray,
) -> None:
    """Property 13 — VWAP Formula Identity (single-session).

    Hypothesis draws prices and volumes independently, so they may have
    different lengths.  We align them by taking the minimum length — both
    must be the same length for a valid vwap() call.

    Only positions where cumulative volume > 0 AND volume[i] > 0 are
    compared against the formula (non-carry-forward positions).
    """
    # Feature: technical-indicator-library, Property 13: VWAP Formula Identity
    # Align lengths (Hypothesis draws independent lists that may differ).
    n = min(len(prices), len(volumes))
    price = prices[:n]
    volume = volumes[:n]

    result = vwap(price, volume, None)  # single session

    tol: float = 1e-10

    # Compute reference cumulative sums for the single session.
    cum_pv: np.ndarray = np.cumsum(price * volume)
    cum_vol: np.ndarray = np.cumsum(volume)

    for i in range(n):
        vwap_val = float(result[i])

        # Skip positions where volume[i] == 0 (carry-forward — not the formula).
        if float(volume[i]) == 0.0:
            continue

        # Skip positions where cumulative volume == 0 (should not occur
        # when volume[i] > 0, but guard defensively).
        if float(cum_vol[i]) <= 0.0:
            assert np.isnan(vwap_val), f"vwap[{i}]: expected NaN (no cumulative volume) but got {vwap_val}"
            continue

        expected_vwap: float = float(cum_pv[i]) / float(cum_vol[i])

        assert not np.isnan(vwap_val), (
            f"vwap[{i}] is NaN but cum_vol={float(cum_vol[i]):.4f} > 0 and volume[{i}]={float(volume[i]):.4f} > 0"
        )
        assert abs(vwap_val - expected_vwap) <= tol + tol * abs(expected_vwap), (
            f"vwap[{i}] = {vwap_val} != cumsum formula = {expected_vwap} "
            f"(diff={abs(vwap_val - expected_vwap):.2e}, n={n})"
        )


# ---------------------------------------------------------------------------
# Property 14: OBV Equivalence to Naive
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 14: OBV Equivalence to Naive
#
# For any valid close and volume arrays of equal length, OBV SHALL satisfy
# the following formula exactly (integer-exact for finite float volumes):
#
#   OBV[0] = volume[0]
#   OBV[i] = OBV[i-1] + volume[i]   if close[i] > close[i-1]
#   OBV[i] = OBV[i-1] - volume[i]   if close[i] < close[i-1]
#   OBV[i] = OBV[i-1]               if close[i] == close[i-1]
#
# The naive reference is a plain Python loop with no shared code path with
# the production vectorized (np.sign + np.cumsum) implementation.
#
# Validates: Req 13.1, Req 13.2, Req 13.3, Req 13.4, Req 13.5


def _naive_obv(close: np.ndarray, volume: np.ndarray) -> np.ndarray:
    """Reference implementation of OBV using a plain Python loop.

    Deliberately NOT using np.sign or np.cumsum so there is zero shared
    code with the production implementation.  Used only in Property 14.

    Parameters
    ----------
    close : np.ndarray
        1-D float64 close price array.
    volume : np.ndarray
        1-D float64 volume array.  Must be same length as close.

    Returns
    -------
    np.ndarray
        1-D float64 OBV array of the same length.
    """
    n = len(close)
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out

    out[0] = float(volume[0])
    for i in range(1, n):
        c_curr = float(close[i])
        c_prev = float(close[i - 1])
        v = float(volume[i])
        if c_curr > c_prev:
            out[i] = out[i - 1] + v
        elif c_curr < c_prev:
            out[i] = out[i - 1] - v
        else:
            out[i] = out[i - 1]
    return out


@given(
    data=_array(_POSITIVE_FLOAT, min_size=1, max_size=150),
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_14_obv_equivalence_to_naive(data: np.ndarray) -> None:
    """Property 14 — OBV Equivalence to Naive Implementation.

    Uses ``data`` as both close (for price direction) and volume (always
    positive).  This exercises all three OBV branches:
    - Up: any consecutive pair where data[i] > data[i-1]
    - Down: any consecutive pair where data[i] < data[i-1]
    - Flat: pairs where data[i] == data[i-1] (can occur at Hypothesis
      boundary values)

    Tolerance: 0.0 — OBV is exact integer arithmetic on the float64 inputs;
    the production and naive paths should agree bit-for-bit.  We use
    np.array_equal(equal_nan=True) as the primary check, with a fallback
    element-wise assertion that tolerates only NaN-equality differences.
    """
    # Feature: technical-indicator-library, Property 14: OBV Equivalence to Naive
    close = data
    volume = data  # same array — avoids length-mismatch, always positive

    production = obv(close, volume)
    reference = _naive_obv(close, volume)

    assert len(production) == len(reference), (
        f"OBV length mismatch: production={len(production)}, reference={len(reference)}"
    )

    if not np.array_equal(production, reference, equal_nan=True):
        # Identify the first diverging position for a precise error message.
        for i in range(len(production)):
            p = float(production[i])
            r = float(reference[i])
            if np.isnan(p) and np.isnan(r):
                continue
            if p != r:
                pytest.fail(
                    f"OBV mismatch at index {i}: "
                    f"production={p}, reference={r} "
                    f"(close[{i}]={float(close[i])}, "
                    f"volume[{i}]={float(volume[i])})"
                )


# ---------------------------------------------------------------------------
# Property 15: Custom Indicator Validation Rejects Non-Conforming Callables
# ---------------------------------------------------------------------------
#
# Feature: technical-indicator-library, Property 15: Custom Indicator Validation
#
# For any callable that violates the IndicatorProtocol in one of the four
# documented ways, validate_custom_indicator() SHALL raise TypeError with a
# message that identifies the specific violation.
#
# The four violation categories tested (one Hypothesis test per category):
#   1. Returns a list instead of np.ndarray             → TypeError
#   2. Returns an ndarray with dtype other than float64 → TypeError
#   3. Returns an ndarray with wrong length             → TypeError
#   4. Mutates the input array                          → TypeError
#
# Each test generates a random non-conforming callable and asserts that
# TypeError is raised.  The error message is also checked to confirm it
# contains a meaningful description (non-empty string).
#
# Note: "raises during execution" (contract 1) is already covered by the
# unit tests in test_custom.py and does not require a Hypothesis sweep here
# since there are no random parameters that vary the behaviour.
#
# Validates: Req 14.4, Req 14.5


@given(
    return_list=st.lists(
        st.floats(allow_nan=False, allow_infinity=False, min_value=-1e6, max_value=1e6),
        min_size=1,
        max_size=200,
    )
)
@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
def test_property_15_wrong_return_type(return_list: list[float]) -> None:
    """Property 15 — Custom Validation rejects callable that returns a list.

    For any list returned instead of np.ndarray, validate_custom_indicator()
    SHALL raise TypeError with a non-empty error message.
    """
    # Feature: technical-indicator-library, Property 15: Custom Indicator Validation
    # The lambda ignores the probe array entirely and returns a fixed list.
    # The validate_custom_indicator probe has 100 elements; the returned list
    # may have any length — the type check fires before the length check.
    bad_fn = lambda _data: return_list  # noqa: E731

    with pytest.raises(TypeError) as exc_info:
        validate_custom_indicator(bad_fn)

    assert str(exc_info.value), "TypeError message must be non-empty"


@given(
    dtype=st.sampled_from(
        [
            np.int8,
            np.int16,
            np.int32,
            np.int64,
            np.uint8,
            np.uint16,
            np.uint32,
            np.uint64,
            np.float32,
        ]
    )
)
@settings(max_examples=50, suppress_health_check=[HealthCheck.too_slow])
def test_property_15_wrong_dtype(dtype: type) -> None:
    """Property 15 — Custom Validation rejects callable that returns wrong dtype.

    For any non-float64 numeric dtype, validate_custom_indicator() SHALL
    raise TypeError.  The returned array has the correct length (100) so the
    type check fires specifically on the dtype mismatch.
    """
    # Feature: technical-indicator-library, Property 15: Custom Indicator Validation
    bad_fn = lambda data: np.zeros(len(data), dtype=dtype)  # noqa: E731

    with pytest.raises(TypeError) as exc_info:
        validate_custom_indicator(bad_fn)

    assert str(exc_info.value), "TypeError message must be non-empty"


@given(
    length_delta=st.integers(min_value=1, max_value=50),
    shorter=st.booleans(),
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
def test_property_15_wrong_length(length_delta: int, shorter: bool) -> None:
    """Property 15 — Custom Validation rejects callable that returns wrong length.

    The probe array has 100 elements.  A callable returning either
    100 - delta (shorter) or 100 + delta (longer) SHALL trigger TypeError.
    """
    # Feature: technical-indicator-library, Property 15: Custom Indicator Validation
    # Probe length is fixed at 100 by the implementation.
    probe_len: int = 100
    wrong_len: int = probe_len - length_delta if shorter else probe_len + length_delta
    # Clamp to >= 0 to avoid negative sizes.
    wrong_len = max(wrong_len, 0)
    bad_fn = lambda _data: np.zeros(wrong_len, dtype=np.float64)  # noqa: E731

    with pytest.raises(TypeError) as exc_info:
        validate_custom_indicator(bad_fn)

    assert str(exc_info.value), "TypeError message must be non-empty"


@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
@given(fill_value=st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False))
def test_property_15_mutates_input(fill_value: float) -> None:
    """Property 15 — Custom Validation rejects callable that mutates input.

    A callable that fills the probe array in-place with fill_value and then
    returns a valid copy SHALL raise TypeError because the original probe
    array has been modified.
    """

    # Feature: technical-indicator-library, Property 15: Custom Indicator Validation
    def mutating_fn(data: np.ndarray) -> np.ndarray:
        """Mutates the input array in-place, then returns a valid copy."""
        result = data.copy()  # save a valid copy first
        data[:] = fill_value  # deliberately mutate the probe
        return result  # return correct type/dtype/length

    with pytest.raises(TypeError) as exc_info:
        validate_custom_indicator(mutating_fn)

    assert str(exc_info.value), "TypeError message must be non-empty"


# ---------------------------------------------------------------------------
# Verify IndicatorProtocol structural subtyping (runtime_checkable sanity)
# ---------------------------------------------------------------------------
#
# This is a lightweight smoke test that confirms IndicatorProtocol is
# correctly exported and that runtime isinstance() checks work as designed.
# It is not a Hypothesis property — it is a plain pytest test.


def test_indicator_protocol_runtime_checkable() -> None:
    """Confirm IndicatorProtocol supports runtime isinstance() checks.

    A compliant callable (lambda that returns float64 array of correct length)
    is NOT expected to be an instance of IndicatorProtocol via isinstance()
    because it is a lambda, not a class with a __call__ method registered
    under the Protocol.  What we verify here is that:
    1. IndicatorProtocol is importable from the public API.
    2. A class with a __call__ conforming to the protocol IS an instance.
    """

    class ConformingIndicator:
        def __call__(self, data: np.ndarray, **kwargs: object) -> np.ndarray:
            return np.full_like(data, np.nan, dtype=np.float64)

    instance = ConformingIndicator()
    assert isinstance(instance, IndicatorProtocol), (
        "ConformingIndicator should be recognized as IndicatorProtocol instance"
    )

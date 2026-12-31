"""Technical indicator computation functions.

All functions in this module are stateless pure functions: no I/O,
no logging, no mutation of input arrays, no access to global state.

Inputs:  1-D np.ndarray (dtype float64)
Outputs: 1-D np.ndarray (dtype float64) or tuple thereof

Import boundary (enforced by ruff + import-linter):
  ALLOWED : numpy, typing, Python stdlib
  FORBIDDEN: pandas, src.live, src.backtest, src.data

GPU-readiness note: No isinstance checks against np.ndarray are used
and no np.asarray coercions are applied to inputs. All array
construction uses _like variants (np.full_like, np.empty_like, etc.)
so that a CuPy array can be substituted without code changes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np


if TYPE_CHECKING:
    from numpy.typing import NDArray


__all__: list[str] = [
    "adx",
    "atr",
    "bollinger_bands",
    "ema",
    "highest",
    "lowest",
    "macd",
    "obv",
    "rsi",
    "sma",
    "stochastic",
    "vwap",
]


# ---------------------------------------------------------------------------
# Module-level private constants
# ---------------------------------------------------------------------------

_MIN_ARRAYS_TO_COMPARE: int = 2
"""Minimum number of arrays required to perform a length comparison."""

_RSI_MAX: float = 100.0
"""Maximum value the RSI can take (used as the boundary constant)."""

_RSI_MIN: float = 0.0
"""Minimum value the RSI can take (used as the boundary constant)."""


# ---------------------------------------------------------------------------
# Private validation helpers (not exported, not public API)
# ---------------------------------------------------------------------------


def _validate_period(
    period: int,
    *,
    min_value: int = 1,
    max_value: int | None = None,
    name: str = "period",
) -> None:
    """Validate an integer period parameter.

    Explicitly rejects bool before the int check because bool is a
    subclass of int in Python — bool values would otherwise pass the
    isinstance(period, int) guard silently.

    Parameters
    ----------
    period : int
        The period value to validate.
    min_value : int
        Inclusive lower bound. Default 1.
    max_value : int | None
        Inclusive upper bound, or None for no upper bound.
    name : str
        Parameter name used in error messages. Default "period".

    Raises
    ------
    TypeError
        If period is a bool or any non-integer type.
    ValueError
        If period is below min_value or above max_value.
    """
    # Bool check MUST come before int check (bool subclasses int)
    if isinstance(period, bool):
        raise TypeError(f"{name} must be an integer, got bool")
    if not isinstance(period, int):
        raise TypeError(f"{name} must be an integer, got {type(period).__name__}")
    if period < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {period}")
    if max_value is not None and period > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {period}")


def _validate_arrays_equal_length(*arrays: NDArray[np.float64], names: list[str] | None = None) -> None:
    """Validate that all supplied arrays share the same length.

    Parameters
    ----------
    *arrays : np.ndarray
        Two or more arrays to compare.
    names : list[str] | None
        Optional human-readable names for each array, used in the error
        message. When provided, must have the same length as arrays.

    Raises
    ------
    ValueError
        If any two arrays have different lengths.
    """
    if len(arrays) < _MIN_ARRAYS_TO_COMPARE:
        return  # Nothing to compare

    reference_len = len(arrays[0])
    for idx, arr in enumerate(arrays[1:], start=1):
        if len(arr) != reference_len:
            if names is not None and len(names) == len(arrays):
                label_a = names[0]
                label_b = names[idx]
            else:
                label_a = "arrays[0]"
                label_b = f"arrays[{idx}]"
            raise ValueError(
                f"Array length mismatch: {label_a} has length {reference_len}, {label_b} has length {len(arr)}"
            )


# ---------------------------------------------------------------------------
# Simple moving indicators
# ---------------------------------------------------------------------------


def sma(data: NDArray[np.float64], period: int) -> NDArray[np.float64]:
    """Compute the Simple Moving Average over a rolling window.

    Uses a vectorized cumulative-sum approach for O(N) performance.
    Output length is always equal to input length.  The first
    ``period - 1`` positions are filled with ``np.nan`` (warmup region).
    If ``period > len(data)`` the entire output is ``np.nan``.

    No Python loops over array elements — computation is fully
    vectorized via ``np.cumsum``.

    GPU-readiness: output is initialized with ``np.full_like`` so that
    a CuPy array passed as *data* propagates its array type through
    the output allocation.

    Parameters
    ----------
    data : np.ndarray
        1-D float64 input price array.  Must not be modified.
    period : int
        Rolling window size.  Must be >= 1.

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as *data*.
        Positions 0 through ``period - 2`` contain ``np.nan``.
        Position ``period - 1`` onward contain the rolling mean.

    Raises
    ------
    TypeError
        If *period* is not a plain ``int`` (bool is explicitly rejected).
    ValueError
        If *period* < 1.

    Examples
    --------
    >>> import numpy as np
    >>> sma(np.array([1.0, 2.0, 3.0, 4.0, 5.0]), period=3)
    array([nan, nan,  2.,  3.,  4.])
    """
    _validate_period(period, min_value=1, name="period")

    # Allocate output filled with NaN; reuses *data* as the _like template
    # so array-backend type (NumPy / future CuPy) is preserved.
    out: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)

    n: int = len(data)

    # If the window is larger than the data, the entire output stays NaN.
    if period > n:
        return out

    # Empty input — return empty output of the same shape.
    if n == 0:
        return out

    # Vectorized rolling mean via prefix-sum trick.
    #
    # cumsum[i] = data[0] + data[1] + ... + data[i]
    #
    # For index i >= period - 1:
    #   window_sum = cumsum[i] - cumsum[i - period]    (i >= period)
    #              = cumsum[i]                          (i == period - 1, first valid)
    #
    # Dividing by period gives the arithmetic mean over the window.
    cumsum: NDArray[np.float64] = np.cumsum(data)

    # First valid position: cumsum[period - 1] / period
    out[period - 1] = cumsum[period - 1] / period

    # Remaining valid positions: sliding window difference
    if period < n:
        out[period:] = (cumsum[period:] - cumsum[:-period]) / period

    return out


def highest(data: NDArray[np.float64], period: int) -> NDArray[np.float64]:
    """Compute the highest value of a rolling window.

    The value at bar ``i`` covers bar ``i`` and the ``period - 1`` bars
    before it, so it never uses a later bar.

    Parameters
    ----------
    data : np.ndarray
        1-D float64 input array, for example the highs.  Must not be modified.
    period : int
        Rolling window size.  Must be >= 1.

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as *data*.  The first
        ``period - 1`` positions are ``np.nan``, as is every position whose
        window holds a NaN.  All NaN if ``period > len(data)``.

    Raises
    ------
    TypeError
        If *period* is not a plain ``int`` (bool is explicitly rejected).
    ValueError
        If *period* < 1.

    Examples
    --------
    >>> import numpy as np
    >>> highest(np.array([1.0, 3.0, 2.0, 1.0]), period=2)
    array([nan,  3.,  3.,  2.])
    """
    _validate_period(period, min_value=1, name="period")

    out: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)
    if period <= len(data):
        # np.max propagates NaN, so a NaN stays visible while it is in the window.
        out[period - 1 :] = np.max(np.lib.stride_tricks.sliding_window_view(data, period), axis=1)
    return out


def lowest(data: NDArray[np.float64], period: int) -> NDArray[np.float64]:
    """Compute the lowest value of a rolling window.

    The value at bar ``i`` covers bar ``i`` and the ``period - 1`` bars
    before it, so it never uses a later bar.

    Parameters
    ----------
    data : np.ndarray
        1-D float64 input array, for example the lows.  Must not be modified.
    period : int
        Rolling window size.  Must be >= 1.

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as *data*.  The first
        ``period - 1`` positions are ``np.nan``, as is every position whose
        window holds a NaN.  All NaN if ``period > len(data)``.

    Raises
    ------
    TypeError
        If *period* is not a plain ``int`` (bool is explicitly rejected).
    ValueError
        If *period* < 1.

    Examples
    --------
    >>> import numpy as np
    >>> lowest(np.array([3.0, 1.0, 2.0, 3.0]), period=2)
    array([nan,  1.,  1.,  2.])
    """
    _validate_period(period, min_value=1, name="period")

    out: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)
    if period <= len(data):
        # np.min propagates NaN, so a NaN stays visible while it is in the window.
        out[period - 1 :] = np.min(np.lib.stride_tricks.sliding_window_view(data, period), axis=1)
    return out


def ema(data: NDArray[np.float64], period: int) -> NDArray[np.float64]:
    """Compute the Exponential Moving Average using alpha = 2 / (period + 1).

    The seed value at index ``period - 1`` is the arithmetic mean of the
    first ``period`` data values (identical to ``sma(data, period)[period-1]``).
    Each subsequent value satisfies the recurrence:

        ema[i] = data[i] * alpha + ema[i-1] * (1 - alpha)

    where ``alpha = 2 / (period + 1)``.

    The first ``period - 1`` positions are ``np.nan`` (warmup region).
    If ``len(data) < period`` the entire output is ``np.nan``.

    .. note::
        This function uses a forward-pass Python loop for the recurrence
        step.  The sequential dependency ``ema[i] = f(ema[i-1])`` cannot
        be vectorized without approximation.
        # Sequential recurrence — cannot be vectorized (accepted deviation from NFR-1.2)

    GPU-readiness: output is initialized with ``np.full_like`` so that a
    CuPy array passed as *data* propagates its array type through the
    output allocation.  The loop body operates on Python scalars extracted
    from the array, which is compatible with CuPy's item() semantics.

    Parameters
    ----------
    data : np.ndarray
        1-D float64 input price array.  Must not be modified.
    period : int
        EMA lookback window.  Must be in the range [2, 2000].

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as *data*.
        Positions 0 through ``period - 2`` contain ``np.nan``.
        Position ``period - 1`` contains the SMA seed.
        Position ``period`` onward contains the EMA recurrence values.

    Raises
    ------
    TypeError
        If *period* is not a plain ``int`` (bool is explicitly rejected).
    ValueError
        If *period* < 2 or *period* > 2000.

    Examples
    --------
    >>> import numpy as np
    >>> ema(np.array([1.0, 2.0, 3.0, 4.0, 5.0]), period=3)
    array([nan, nan,  2.,  3.,  4.])
    """
    _validate_period(period, min_value=2, max_value=2000, name="period")

    # Allocate output filled with NaN; reuses *data* as the _like template
    # so array-backend type (NumPy / future CuPy) is preserved.
    out: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)

    n: int = len(data)

    # Insufficient data — entire output stays NaN.
    if n < period:
        return out

    # Smoothing multiplier
    alpha: float = 2.0 / (period + 1)
    one_minus_alpha: float = 1.0 - alpha

    # Seed: SMA of first `period` values at index period - 1.
    # np.mean() propagates NaN naturally — if any of the seed values is
    # NaN the seed itself becomes NaN, and the recurrence then emits NaN
    # for all subsequent positions (IEEE 754 arithmetic).
    seed: float = float(np.mean(data[:period]))
    out[period - 1] = seed

    # Sequential recurrence — cannot be vectorized (accepted deviation from NFR-1.2)
    prev: float = seed
    for i in range(period, n):
        # float() extracts a Python scalar; if data[i] is NaN the result
        # is NaN and remains NaN for all i' > i (IEEE 754 propagation).
        curr: float = float(data[i]) * alpha + prev * one_minus_alpha
        out[i] = curr
        prev = curr

    return out


# ---------------------------------------------------------------------------
# Momentum indicators
# ---------------------------------------------------------------------------


def rsi(data: NDArray[np.float64], period: int) -> NDArray[np.float64]:
    """Compute the Relative Strength Index using Wilder's smoothing.

    The RSI is calculated in three phases:

    1. **Differences**: ``delta[i] = data[i] - data[i-1]`` for ``i >= 1``.
       ``delta`` has length ``n-1`` (one element shorter than ``data``).

    2. **Gains and losses**:
       - ``gain[i] = max(delta[i], 0)``
       - ``loss[i] = max(-delta[i], 0)``

    3. **Wilder's smoothing** (``alpha = 1 / period``):
       - Seed at index ``period - 1`` of the delta arrays: arithmetic mean of
         the first ``period`` gains (resp. losses).
       - Recurrence for ``i >= period``:
         ``avg_gain[i] = gain[i] * alpha + avg_gain[i-1] * (1 - alpha)``
         (identical formula for ``avg_loss``).

    4. **RSI**:
       ``RS = avg_gain / avg_loss``
       ``RSI = 100 - (100 / (1 + RS))``

       Special cases (avoid division by zero, enforce bounds):
       - ``avg_loss == 0`` and ``avg_gain > 0`` → RSI = 100.0 (all gains)
       - ``avg_loss == 0`` and ``avg_gain == 0`` → RSI = 100.0
         (flat / no movement: convention for "all gains")
       - NaN in ``avg_gain`` or ``avg_loss`` → RSI propagates NaN.
       - Result explicitly clamped to ``[0.0, 100.0]`` via conditional
         (Python's built-in min/max have undefined NaN semantics and must
         not be used for this guard).

    The first ``period`` output positions are ``np.nan`` (warmup region):
    the ``diff`` operation consumes one position, and Wilder's smoothing
    requires ``period`` delta values, so the first valid RSI sits at
    output index ``period`` (0-based).

    If ``len(data) <= period`` the entire output is ``np.nan``.

    .. note::
        Uses a forward-pass Python loop for Wilder's smoothing recurrence.
        # Sequential recurrence — cannot be vectorized (accepted deviation from NFR-1.2)

    GPU-readiness: output initialized with ``np.full_like`` so that a
    CuPy array passed as *data* propagates its type through the allocation.

    Parameters
    ----------
    data : np.ndarray
        1-D float64 input price array.  Must not be modified.
    period : int
        RSI lookback window.  Must be >= 2.

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as *data*.
        Positions 0 through ``period`` (inclusive) contain ``np.nan``.
        Positions ``period + 1`` onward contain the RSI values in [0, 100].

    Raises
    ------
    TypeError
        If *period* is not a plain ``int`` (bool is explicitly rejected).
    ValueError
        If *period* < 2.

    Examples
    --------
    >>> import numpy as np
    >>> rsi(np.arange(1.0, 21.0), period=14)
    array([nan, nan, nan, nan, nan, nan, nan, nan, nan, nan, nan, nan, nan,
           nan, nan, 100., 100., 100., 100., 100.])
    """
    _validate_period(period, min_value=2, name="period")

    # Allocate output filled with NaN; reuses *data* as the _like template
    # so array-backend type (NumPy / future CuPy) is preserved.
    out: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)

    n: int = len(data)

    # Need at least period + 1 data points: period deltas (from period+1 prices)
    # are required to compute the Wilder seed plus at least one valid RSI value.
    # If n <= period, we cannot even form the seed, so the entire output is NaN.
    if n <= period:
        return out

    # --- Phase 1: price differences (length n-1) ---
    # delta[i] = data[i+1] - data[i]  (raw diff, no NaN insertion)
    # np.diff does not produce NaN for the missing i=0 position — the output
    # is simply shorter by one element. The warmup accounting absorbs this.
    delta: NDArray[np.float64] = np.diff(data)  # shape: (n-1,)

    # --- Phase 2: separate gains and losses ---
    # np.maximum propagates NaN faithfully (IEEE 754: max(NaN, x) = NaN).
    # np.where is intentionally NOT used here because np.where(NaN > 0, NaN, 0)
    # evaluates to 0.0 — silently discarding the NaN signal.
    gain: NDArray[np.float64] = np.maximum(delta, 0.0)
    loss: NDArray[np.float64] = np.maximum(-delta, 0.0)

    # --- Phase 3: Wilder's smoothing (alpha = 1/period) ---
    # Seed: arithmetic mean of the first `period` gains/losses.
    # Index `period - 1` in delta-space corresponds to output index `period`
    # in data-space (the first valid RSI position).
    alpha: float = 1.0 / period
    one_minus_alpha: float = 1.0 - alpha

    # Seed values — np.mean propagates NaN naturally if any element is NaN.
    avg_gain: float = float(np.mean(gain[:period]))
    avg_loss: float = float(np.mean(loss[:period]))

    # Compute the first RSI at output index `period` (data-space index).
    # At this point avg_gain/avg_loss are the Wilder seeds.
    _rsi_at: int = period  # output array index of the first valid RSI

    def _compute_rsi_value(ag: float, al: float) -> float:
        """Convert smoothed gain/loss pair to an RSI scalar in [0, 100].

        NaN in either input is propagated explicitly — Python's built-in
        min/max have undefined behaviour with NaN operands and MUST NOT
        be used for the IEEE-754 clamp guard.
        """
        import math

        # Propagate NaN explicitly — must check before any arithmetic.
        # float('nan') is not equal to anything including 0.0, so the
        # al==0.0 guard below would silently pass a NaN through.
        if math.isnan(ag) or math.isnan(al):
            return float("nan")
        if al == 0.0:
            # All gains (or flat): RSI = 100 by convention.
            return _RSI_MAX
        rs: float = ag / al
        value: float = _RSI_MAX - (_RSI_MAX / (1.0 + rs))
        # IEEE-754 guard: clamp to [0, 100].  Use explicit conditional rather
        # than Python's built-in min/max which have undefined NaN semantics.
        if value < _RSI_MIN:
            return _RSI_MIN
        if value > _RSI_MAX:
            return _RSI_MAX
        return value

    out[_rsi_at] = _compute_rsi_value(avg_gain, avg_loss)

    # --- Phase 4: sequential recurrence for subsequent values ---
    # Sequential recurrence — cannot be vectorized (accepted deviation from NFR-1.2)
    for i in range(period, n - 1):
        # i is the index into delta / gain / loss arrays (0-based).
        # The corresponding output index in data-space is i + 1.
        avg_gain = float(gain[i]) * alpha + avg_gain * one_minus_alpha
        avg_loss = float(loss[i]) * alpha + avg_loss * one_minus_alpha
        out[i + 1] = _compute_rsi_value(avg_gain, avg_loss)

    return out


def macd(
    data: NDArray[np.float64],
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9,
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    """Compute the Moving Average Convergence Divergence indicator.

    Returns three arrays of the same length as *data*:

    - **MACD line**: ``ema(data, fast_period) - ema(data, slow_period)``
    - **Signal line**: ``ema(macd_line, signal_period)`` computed over the
      non-NaN region of the MACD line and re-embedded into the full-length
      output array.
    - **Histogram**: ``macd_line - signal_line``

    **Warmup**:
    The MACD line's first valid value is at index ``slow_period - 1``
    (EMA warmup convention: ``period - 1`` NaN positions).  The signal
    line applies a further EMA warmup of ``signal_period - 1`` positions
    on top.  Therefore the first valid position for all three outputs is:

        warmup_end = slow_period + signal_period - 2  (0-based inclusive)

    Positions ``0 .. warmup_end - 1`` are ``np.nan`` in all three outputs.
    The *first non-NaN* position is at index ``slow_period + signal_period - 2``.

    **Signal line computation detail**:
    The signal EMA is computed on the contiguous non-NaN slice of
    ``macd_line`` (starting at index ``slow_period - 1``).  The resulting
    array is then embedded back into a full-length NaN-filled output array
    at the correct offset, so the caller receives a length-N array.

    **NaN propagation**:
    Any NaN in *data* propagates through all three outputs from that
    position onward, following standard IEEE 754 rules via the underlying
    ``ema()`` calls.

    **Period validation** (fail-fast, raises before any computation):
    - ``fast_period`` must be an ``int`` in the range ``[2, 2000]``
    - ``slow_period`` must be an ``int`` in the range ``[2, 2000]``
    - ``signal_period`` must be an ``int`` in the range ``[2, 2000]``
    - ``fast_period`` must be strictly less than ``slow_period``

    Parameters
    ----------
    data : np.ndarray
        1-D float64 input price array.  Must not be modified.
    fast_period : int
        Fast EMA lookback window.  Must be in ``[2, 2000]`` and strictly
        less than *slow_period*.  Default 12.
    slow_period : int
        Slow EMA lookback window.  Must be in ``[2, 2000]``.  Default 26.
    signal_period : int
        Signal line EMA lookback window.  Must be in ``[2, 2000]``.
        Default 9.

    Returns
    -------
    tuple[np.ndarray, np.ndarray, np.ndarray]
        ``(macd_line, signal_line, histogram)`` — three 1-D float64 arrays
        of length ``len(data)``.  NaN fills positions before the warmup
        region ends.

    Raises
    ------
    TypeError
        If any period is not a plain ``int`` (bool is explicitly rejected).
    ValueError
        If any period is out of range, or if ``fast_period >= slow_period``.

    Examples
    --------
    >>> import numpy as np
    >>> m, s, h = macd(np.arange(1.0, 50.0), fast_period=3, slow_period=6, signal_period=3)
    >>> # First valid index = 6 + 3 - 2 = 7
    >>> print(np.isnan(m[:7]).all(), not np.isnan(m[7]))
    True True
    """
    # --- Parameter validation (fail-fast) ---
    _validate_period(fast_period, min_value=2, max_value=2000, name="fast_period")
    _validate_period(slow_period, min_value=2, max_value=2000, name="slow_period")
    _validate_period(signal_period, min_value=2, max_value=2000, name="signal_period")

    # fast_period must be strictly less than slow_period — same constraint
    # as the spec: "Validates fast_period < slow_period, all periods >= 2".
    if fast_period >= slow_period:
        raise ValueError(f"fast_period must be < slow_period, got fast_period={fast_period}, slow_period={slow_period}")

    n: int = len(data)

    # --- MACD line: fast EMA minus slow EMA ---
    fast_ema: NDArray[np.float64] = ema(data, fast_period)
    slow_ema: NDArray[np.float64] = ema(data, slow_period)
    macd_line: NDArray[np.float64] = fast_ema - slow_ema

    # Allocate full-length NaN output arrays for signal and histogram.
    signal_line: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)
    histogram: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)

    # --- Signal line: EMA of macd_line over the non-NaN region ---
    # The MACD line's first valid value is at index (slow_period - 1).
    # We extract the contiguous slice from that index onward and compute
    # the EMA of that slice.  The EMA output has its own (signal_period-1)
    # NaN warmup, so the first non-NaN signal sits at:
    #   data-space index = (slow_period - 1) + (signal_period - 1)
    #                    = slow_period + signal_period - 2
    macd_valid_start: int = slow_period - 1

    if n > macd_valid_start:
        # Extract the non-NaN macd_line slice.
        macd_slice: NDArray[np.float64] = macd_line[macd_valid_start:]

        # Compute EMA of the macd slice.  ema() uses min_value=2 and
        # returns a full-length NaN-prefixed array of len(macd_slice).
        signal_slice: NDArray[np.float64] = ema(macd_slice, signal_period)

        # Re-embed into the full-length signal_line output array.
        signal_line[macd_valid_start:] = signal_slice

    # --- Histogram: macd_line minus signal_line ---
    # Both arrays are NaN-safe: NaN - NaN = NaN, NaN - value = NaN.
    # Only positions where both macd_line and signal_line are non-NaN
    # will produce a non-NaN histogram value.
    histogram = macd_line - signal_line

    return macd_line, signal_line, histogram


def bollinger_bands(
    data: NDArray[np.float64],
    period: int = 20,
    num_std: float = 2.0,
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    """Compute Bollinger Bands (upper, middle, lower) over a rolling window.

    Returns three 1-D float64 arrays of the same length as *data*:

    - **middle**: ``sma(data, period)``
    - **upper**: ``middle + num_std * rolling_std``
    - **lower**: ``middle - num_std * rolling_std``

    The rolling standard deviation uses the **population** formula (``ddof=0``),
    computed via two cumsum passes to avoid any Python loop over array elements:

        mean_x  = sma_value  (already computed)
        mean_x2 = rolling mean of x² over the same window
        var     = mean_x2 - mean_x²       (population variance, ddof=0)
        std     = sqrt(max(var, 0))        (clamp for floating-point precision)

    **NaN propagation**: Any NaN in a window position contaminates the entire
    cumsum suffix, propagating NaN through all outputs from that position onward
    (IEEE 754 behaviour of ``np.cumsum``).

    **Warmup**: the first ``period - 1`` positions in all three outputs are
    ``np.nan``.  If ``period > len(data)`` the entire output is ``np.nan``.

    No Python loops over array elements — fully vectorized via ``np.cumsum``.

    GPU-readiness: outputs are initialized with ``np.full_like`` so that a
    CuPy array passed as *data* propagates its array type through all
    output allocations.

    Parameters
    ----------
    data : np.ndarray
        1-D float64 input price array.  Must not be modified.
    period : int
        Rolling window size.  Must be >= 2.
    num_std : float
        Number of standard deviations for the band width.  Must be >= 0.0.

    Returns
    -------
    tuple[np.ndarray, np.ndarray, np.ndarray]
        ``(upper, middle, lower)`` — three 1-D float64 arrays of length
        ``len(data)``.  Positions 0 through ``period - 2`` are ``np.nan``.

    Raises
    ------
    TypeError
        If *period* is not a plain ``int`` (bool is explicitly rejected).
    ValueError
        If *period* < 2, or if *num_std* < 0.0.

    Examples
    --------
    >>> import numpy as np
    >>> u, m, l = bollinger_bands(np.arange(1.0, 21.0), period=10, num_std=2.0)
    >>> print(u[-3:])
    [17.13174...  18.13174...  19.13174...]
    """
    _validate_period(period, min_value=2, name="period")

    if num_std < 0.0:
        raise ValueError(f"num_std must be >= 0.0, got {num_std}")

    n: int = len(data)

    # Allocate all three outputs filled with NaN.
    upper: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)
    middle: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)
    lower: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)

    # Empty or too-short input — return all-NaN outputs.
    if n == 0 or period > n:
        return upper, middle, lower

    # --- Middle band: SMA ---
    middle = sma(data, period)

    # --- Rolling population standard deviation via two cumsum passes ---
    #
    # Population variance (ddof=0):
    #   Var[X] = E[X²] - (E[X])²
    #          = mean(x²) - mean(x)²
    #
    # Pass 1: cumsum of x²  → rolling mean of x² via the prefix-sum trick.
    # Pass 2: cumsum of x   → sma() already does this; middle[] holds mean(x).
    #
    # For window ending at index i (i >= period - 1):
    #   mean_x2[i] = (sum_sq[i] - sum_sq[i - period]) / period   for i >= period
    #              =  sum_sq[i]                       / period    for i == period-1
    #   var[i]     = mean_x2[i] - middle[i]²
    #   std[i]     = sqrt(max(var[i], 0))   # clamp negatives from fp precision

    # Allocate rolling std array (same NaN footprint as middle).
    rolling_std: NDArray[np.float64] = np.full_like(data, np.nan, dtype=np.float64)

    sum_sq: NDArray[np.float64] = np.cumsum(data**2)

    # First valid position (index = period - 1):
    mean_x2_first: float = float(sum_sq[period - 1]) / period
    mean_x_first: float = float(middle[period - 1])
    var_first: float = mean_x2_first - mean_x_first**2
    rolling_std[period - 1] = float(np.sqrt(max(var_first, 0.0)))

    # Remaining valid positions (index = period .. n-1):
    if period < n:
        mean_x2: NDArray[np.float64] = (sum_sq[period:] - sum_sq[: n - period]) / period
        mean_x: NDArray[np.float64] = middle[period:]
        var: NDArray[np.float64] = mean_x2 - mean_x**2
        # Clamp tiny floating-point negatives to zero before sqrt.
        rolling_std[period:] = np.sqrt(np.maximum(var, 0.0))

    # --- Upper and lower bands ---
    upper = middle + num_std * rolling_std
    lower = middle - num_std * rolling_std

    return upper, middle, lower


def atr(
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    close: NDArray[np.float64],
    period: int,
) -> NDArray[np.float64]:
    """Compute the Average True Range using Wilder's smoothing.

    True Range for each bar is defined as:

        TR[0] = high[0] - low[0]   (no previous close available)
        TR[i] = max(
                    high[i] - low[i],
                    abs(high[i] - close[i-1]),
                    abs(low[i]  - close[i-1])
                )               for i >= 1

    The ATR is then computed in two phases:

    1. **Seed** (Wilder's initial value):
       ``ATR[period - 1] = mean(TR[0 : period])``
       — the arithmetic mean of the first ``period`` True Range values.

    2. **Recurrence** for ``i >= period``:
       ``ATR[i] = ATR[i-1] * (period - 1) / period + TR[i] / period``

    This is the canonical Wilder smoothing formula where
    ``(period - 1) / period`` is the decay factor (equivalent to
    ``1 - alpha`` with ``alpha = 1 / period``).

    **Warmup**: the first ``period - 1`` output positions are ``np.nan``
    (warmup region).  If any input array has length < ``period`` the
    entire output is ``np.nan``.

    **NaN propagation**: any ``np.nan`` value in ``high``, ``low``, or
    ``close`` propagates through the TR calculation and into all
    subsequent ATR values via IEEE 754 arithmetic (the forward recurrence
    carries NaN forward indefinitely once it appears).

    **Multi-array validation**: all three input arrays must share the
    same length; validated via ``_validate_arrays_equal_length``.

    .. note::
        Uses a forward-pass Python loop for Wilder's smoothing.
        # Sequential recurrence — cannot be vectorized
        # (accepted deviation from NFR-1.2)

    GPU-readiness: output initialized with ``np.full_like`` referencing
    *high* so that a CuPy array input propagates its backend type through
    the output allocation.

    Parameters
    ----------
    high : np.ndarray
        1-D float64 array of bar high prices.  Must not be modified.
    low : np.ndarray
        1-D float64 array of bar low prices.  Must not be modified.
    close : np.ndarray
        1-D float64 array of bar close prices.  Must not be modified.
    period : int
        ATR lookback window.  Must be >= 1.

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as the input arrays.
        Positions 0 through ``period - 2`` contain ``np.nan``.
        Position ``period - 1`` onward contains the ATR values
        (all non-negative for valid high/low/close data).

    Raises
    ------
    TypeError
        If *period* is not a plain ``int`` (bool explicitly rejected).
    ValueError
        If *period* < 1, or if the input arrays have different lengths.

    Examples
    --------
    >>> import numpy as np
    >>> h = np.array([5., 6., 7., 8., 9.])
    >>> l = np.array([1., 2., 3., 4., 5.])
    >>> c = np.array([3., 4., 5., 6., 7.])
    >>> atr(h, l, c, period=3)
    array([nan, nan,  4., ...])
    """
    _validate_period(period, min_value=1, name="period")
    _validate_arrays_equal_length(high, low, close, names=["high", "low", "close"])

    # Allocate output filled with NaN, using high as the _like template
    # so array-backend type (NumPy / future CuPy) is preserved.
    out: NDArray[np.float64] = np.full_like(high, np.nan, dtype=np.float64)

    n: int = len(high)

    # Insufficient data — entire output stays NaN.
    if n < period:
        return out

    # ----------------------------------------------------------------
    # Phase 1: compute the True Range array (vectorized, length n)
    # ----------------------------------------------------------------
    # TR[0] = high[0] - low[0]  (no previous close)
    # TR[i] = max(high[i]-low[i],
    #             abs(high[i]-close[i-1]),
    #             abs(low[i] -close[i-1]))   for i >= 1
    #
    # Vectorized construction:
    #   component_a[1:] = high[1:] - low[1:]
    #   component_b[1:] = abs(high[1:] - close[:-1])
    #   component_c[1:] = abs(low[1:]  - close[:-1])
    # Then TR[i] = max of all three components element-wise.
    # For i=0, TR[0] = high[0] - low[0] (set separately).

    # Allocate TR using full_like to preserve array backend.
    tr: NDArray[np.float64] = np.full_like(high, np.nan, dtype=np.float64)

    # Index 0: no previous close available.
    tr[0] = float(high[0]) - float(low[0])

    if n > 1:
        # Each of the three True Range components for i >= 1.
        hl: NDArray[np.float64] = high[1:] - low[1:]
        hc: NDArray[np.float64] = np.abs(high[1:] - close[:-1])
        lc: NDArray[np.float64] = np.abs(low[1:] - close[:-1])
        # Element-wise maximum of all three components.
        # np.maximum propagates NaN (IEEE 754: max(NaN, x) = NaN).
        tr[1:] = np.maximum(hl, np.maximum(hc, lc))

    # ----------------------------------------------------------------
    # Phase 2: Wilder's smoothing seed
    # ----------------------------------------------------------------
    # Initial ATR = arithmetic mean of the first `period` TR values.
    # np.mean propagates NaN naturally — if any TR in the seed window
    # is NaN the seed becomes NaN, and the recurrence forwards NaN
    # through all subsequent positions (IEEE 754 propagation).
    seed: float = float(np.mean(tr[:period]))
    out[period - 1] = seed

    # ----------------------------------------------------------------
    # Phase 3: Wilder's smoothing recurrence
    # ----------------------------------------------------------------
    # ATR[i] = ATR[i-1] * (period-1)/period + TR[i]/period
    # Equivalent to: ATR[i] = (1-alpha)*ATR[i-1] + alpha*TR[i]
    # where alpha = 1/period (Wilder's convention).
    #
    # Sequential recurrence — cannot be vectorized
    # (accepted deviation from NFR-1.2)
    decay: float = float(period - 1) / float(period)
    alpha: float = 1.0 / float(period)

    prev: float = seed
    for i in range(period, n):
        curr: float = prev * decay + float(tr[i]) * alpha
        out[i] = curr
        prev = curr

    return out


# ---------------------------------------------------------------------------
# ADX internal helper — module-level to satisfy PLR0915 statement budget
# ---------------------------------------------------------------------------

_ADX_MAX: float = 100.0
"""Upper bound for ADX, +DI, -DI, and DX values (same as RSI upper bound)."""


def _di_to_dx(pdm_sm: float, mdm_sm: float, tr_sm: float) -> float:
    """Convert smoothed +DM, -DM, TR scalars to a DX value in [0.0, 100.0].

    Called once per bar inside ``adx()``'s recurrence loop.  Extracted at
    module level to satisfy the PLR0915 statement-count lint budget.

    Parameters
    ----------
    pdm_sm : float
        Wilder-smoothed Plus Directional Movement value.
    mdm_sm : float
        Wilder-smoothed Minus Directional Movement value.
    tr_sm : float
        Wilder-smoothed True Range value.

    Returns
    -------
    float
        DX scalar in [0.0, 100.0], or ``nan`` if any input is ``nan``.
        Returns 0.0 when ``smoothed_TR == 0`` or ``+DI + -DI == 0``
        (Req 10.6: no directional movement → DX = 0.0).
    """
    import math

    # Propagate NaN faithfully — must check before any arithmetic.
    if math.isnan(pdm_sm) or math.isnan(mdm_sm) or math.isnan(tr_sm):
        return float("nan")

    # Flat market: avoid divide-by-zero on TR.
    if tr_sm == 0.0:
        return 0.0

    p_di: float = (pdm_sm / tr_sm) * _ADX_MAX
    m_di: float = (mdm_sm / tr_sm) * _ADX_MAX

    di_sum: float = p_di + m_di
    # Req 10.6: when +DI + -DI == 0, DX = 0.
    if di_sum == 0.0:
        return 0.0

    dx_val: float = abs(p_di - m_di) / di_sum * _ADX_MAX
    # Floating-point guard: clamp to [0, 100].
    if dx_val < 0.0:
        return 0.0
    if dx_val > _ADX_MAX:
        return _ADX_MAX
    return dx_val


def adx(
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    close: NDArray[np.float64],
    period: int,
) -> NDArray[np.float64]:
    """Compute the Average Directional Index using Wilder's smoothing.

    The ADX is computed in six sequential phases:

    **Phase 1 — Directional Movement** (for ``i >= 1``):

        up_move[i]   = high[i]  - high[i-1]
        down_move[i] = low[i-1] - low[i]

        +DM[i] = max(up_move[i], 0)   if up_move[i]   > down_move[i], else 0
        -DM[i] = max(down_move[i], 0) if down_move[i] > up_move[i],   else 0

        Special case (equal moves): when ``up_move == down_move``, both
        +DM and -DM are 0.  (Ties resolve to neither direction.)

    **Phase 2 — True Range** (for ``i >= 1``; same definition as ``atr()``):

        TR[i] = max(high[i]-low[i], |high[i]-close[i-1]|, |low[i]-close[i-1]|)

        Note: ``close`` is used only for the TR calculation, not for DM.
        The DM arrays (+DM, -DM) have ``n-1`` elements (no bar 0).

    **Phase 3 — Wilder's Smoothing Pass 1** (over ``period`` bars of the
    ``n-1`` element DM/TR arrays):

        seed_TR   = mean(TR[1:period+1])          (i.e., TR bars 1..period)
        seed_+DM  = mean(+DM[0:period])
        seed_-DM  = mean(-DM[0:period])

        Subsequent recurrence (Wilder's, alpha = 1/period):
          smoothed_TR[i]  = smoothed_TR[i-1]  * (period-1)/period + TR_curr/period
          smoothed_+DM[i] = smoothed_+DM[i-1] * (period-1)/period + pDM_curr/period
          smoothed_-DM[i] = smoothed_-DM[i-1] * (period-1)/period + mDM_curr/period

    **Phase 4 — Directional Indicators**:

        +DI[i] = (smoothed_+DM[i] / smoothed_TR[i]) * 100
        -DI[i] = (smoothed_-DM[i] / smoothed_TR[i]) * 100

        When ``smoothed_TR[i] == 0``: +DI = -DI = 0.0 (avoid divide-by-zero).

    **Phase 5 — DX**:

        DX[i] = abs(+DI[i] - -DI[i]) / (+DI[i] + -DI[i]) * 100

        When ``+DI[i] + -DI[i] == 0``: DX = 0.0 (Req 10.6).

    **Phase 6 — Wilder's Smoothing Pass 2** (ADX):

        seed_ADX = mean(DX[0:period])            (arithmetic mean of first period DX)
        ADX recurrence: ADX[i] = ADX[i-1] * (period-1)/period + DX[i]/period

    **Warmup**:

    - DM/TR arrays have ``n-1`` elements (bar 0 is excluded from DM).
    - Pass-1 seed is placed at output index ``period`` (0-based in data-space,
      corresponding to the ``period``-th bar of DM/TR).
    - Pass-2 seed is placed at output index ``2*period - 1``.
    - Total NaN count: ``2*period - 1`` positions (indices 0 .. 2*period - 2).
    - First valid ADX at output index ``2*period - 1``.

    If ``n < 2*period``, the entire output is ``np.nan``.

    **Bounds**: all non-NaN ADX values lie in [0.0, 100.0].

    **NaN propagation**: any ``np.nan`` in ``high``, ``low``, or ``close``
    propagates through TR and DM into both Wilder passes via IEEE 754
    arithmetic.

    .. note::
        # Sequential recurrence — cannot be vectorized (accepted deviation from NFR-1.2)

    GPU-readiness: output allocated with ``np.full_like`` referencing
    ``close`` so that a CuPy array input propagates its backend type.

    Parameters
    ----------
    high : np.ndarray
        1-D float64 array of bar high prices.  Must not be modified.
    low : np.ndarray
        1-D float64 array of bar low prices.  Must not be modified.
    close : np.ndarray
        1-D float64 array of bar close prices.  Must not be modified.
    period : int
        ADX smoothing period.  Must be >= 2.

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as ``high``.
        Positions 0 through ``2*period - 2`` are ``np.nan``.
        Position ``2*period - 1`` onward contains ADX values in [0, 100].

    Raises
    ------
    TypeError
        If ``period`` is not a plain ``int`` (bool explicitly rejected).
    ValueError
        If ``period`` < 2, or if the input arrays have different lengths.

    Examples
    --------
    >>> import numpy as np
    >>> rng = np.random.default_rng(42)
    >>> h = rng.random(50) + 50
    >>> l = rng.random(50) + 48
    >>> c = rng.random(50) + 49
    >>> result = adx(h, l, c, period=14)
    >>> print(result[-5:])          # doctest: +SKIP
    """
    # --- Fail-fast parameter validation ---
    _validate_period(period, min_value=2, name="period")
    _validate_arrays_equal_length(high, low, close, names=["high", "low", "close"])

    n: int = len(high)

    # Allocate output filled with NaN; use close as _like template.
    out: NDArray[np.float64] = np.full_like(close, np.nan, dtype=np.float64)

    # Minimum bars required: the DM/TR arrays have n-1 elements.
    # Pass-1 seed uses period elements (indices 0..period-1 of DM/TR).
    # Pass-2 seed uses period DX values (indices 0..period-1 of DX).
    # Total bars needed: 1 (for bar-0, excluded from DM) + 2*period = 2*period+1? No:
    # DM has n-1 elements; pass-2 seed needs period DX values; each DX needs one
    # pass-1 smoothed value; pass-1 seed sits at dm_index 0..period-1.
    # First valid DX is at dm_index period-1 (output index period).
    # First valid ADX needs period DX values: dm_indices period-1..2*period-2
    #   → output index 2*period-1 (0-based).
    # So we need n >= 2*period (i.e., at least 2*period bars).
    if n < 2 * period:
        return out

    # ----------------------------------------------------------------
    # Phase 1 + 2: Compute +DM, -DM, TR for bars i=1..n-1 (length n-1)
    # ----------------------------------------------------------------
    # All three have length (n-1).  Index j in these arrays corresponds to
    # bar index j+1 in the original price arrays.

    # up_move and down_move
    up_move: NDArray[np.float64] = high[1:] - high[:-1]  # shape (n-1,)
    down_move: NDArray[np.float64] = low[:-1] - low[1:]  # shape (n-1,)

    # +DM: up_move when up_move > down_move AND up_move > 0; else 0
    # -DM: down_move when down_move > up_move AND down_move > 0; else 0
    #
    # Edge cases (Req 10.1):
    #   - up_move == down_move → both are 0 (ties resolve to neither)
    #   - up_move <= 0 → +DM = 0 (no upward move)
    #   - down_move <= 0 → -DM = 0 (no downward move)
    #
    # np.where evaluates both branches before selecting — this is safe
    # with NaN because NaN > x is False, so NaN inputs produce 0 in the
    # directional movement (NaN in up_move → +DM = 0 and -DM = 0).
    # However TR will still carry NaN forward via np.maximum (correct).
    plus_dm: NDArray[np.float64] = np.where(
        (up_move > down_move) & (up_move > 0.0),
        up_move,
        0.0,
    )
    minus_dm: NDArray[np.float64] = np.where(
        (down_move > up_move) & (down_move > 0.0),
        down_move,
        0.0,
    )

    # True Range for bars 1..n-1 (no bar-0 TR needed for ADX)
    hl: NDArray[np.float64] = high[1:] - low[1:]
    hc: NDArray[np.float64] = np.abs(high[1:] - close[:-1])
    lc: NDArray[np.float64] = np.abs(low[1:] - close[:-1])
    tr: NDArray[np.float64] = np.maximum(hl, np.maximum(hc, lc))  # shape (n-1,)

    # ----------------------------------------------------------------
    # Phase 3: Wilder's smoothing Pass 1 — seed +DM, -DM, TR
    # ----------------------------------------------------------------
    # Seeds are arithmetic means of the first `period` DM/TR values.
    # np.mean propagates NaN naturally.
    s_tr: float = float(np.mean(tr[:period]))
    s_pdm: float = float(np.mean(plus_dm[:period]))
    s_mdm: float = float(np.mean(minus_dm[:period]))

    coeff_prev: float = float(period - 1) / float(period)
    coeff_new: float = 1.0 / float(period)

    # ----------------------------------------------------------------
    # Phase 4 + 5: Compute DX values
    # ----------------------------------------------------------------
    # _di_to_dx is a module-level helper (defined above adx()).
    # Compute DX for the seed position (DM/TR index period-1)
    dx_seed: float = _di_to_dx(s_pdm, s_mdm, s_tr)

    # Build the DX array for ADX-seed accumulation.
    # We need period DX values before we can compute the ADX seed.
    # After that every new DX updates the ADX recurrence.
    #
    # Sequential recurrence — cannot be vectorized (accepted deviation from NFR-1.2)

    # Accumulate first (period) DX values for the ADX seed.
    dx_window: list[float] = [dx_seed]

    j: int = period  # DM/TR index (0-based, so bar index j+1)
    while len(dx_window) < period and j <= n - 2:
        s_tr = s_tr * coeff_prev + float(tr[j]) * coeff_new
        s_pdm = s_pdm * coeff_prev + float(plus_dm[j]) * coeff_new
        s_mdm = s_mdm * coeff_prev + float(minus_dm[j]) * coeff_new
        dx_window.append(_di_to_dx(s_pdm, s_mdm, s_tr))
        j += 1

    # If we couldn't fill the ADX seed window, the output stays all-NaN.
    if len(dx_window) < period:
        return out

    # ADX seed = arithmetic mean of first `period` DX values.
    adx_seed: float = float(np.mean(np.array(dx_window, dtype=np.float64)))

    # Output index for the ADX seed: first DX is at output index `period`
    # (bar-space), and the ADX seed is `period` DX values later, so:
    #   adx_seed_output_index = period + (period - 1) = 2*period - 1
    adx_seed_output_idx: int = 2 * period - 1
    out[adx_seed_output_idx] = adx_seed

    # ----------------------------------------------------------------
    # Phase 6: ADX recurrence from index adx_seed_output_idx+1 onward
    # ----------------------------------------------------------------
    # ADX[i] = ADX[i-1] * (period-1)/period + DX[i] * (1/period)
    # j continues from where we left off.
    prev_adx: float = adx_seed
    while j <= n - 2:
        s_tr = s_tr * coeff_prev + float(tr[j]) * coeff_new
        s_pdm = s_pdm * coeff_prev + float(plus_dm[j]) * coeff_new
        s_mdm = s_mdm * coeff_prev + float(minus_dm[j]) * coeff_new
        dx_val: float = _di_to_dx(s_pdm, s_mdm, s_tr)
        curr_adx: float = prev_adx * coeff_prev + dx_val * coeff_new
        # Store at data-space output index = j + 1 (DM/TR bar j → data bar j+1)
        out[j + 1] = curr_adx
        prev_adx = curr_adx
        j += 1

    return out


def stochastic(
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    close: NDArray[np.float64],
    k_period: int = 14,
    d_period: int = 3,
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Compute the Stochastic Oscillator (%K and %D lines).

    **%K** is the fast stochastic line:

        %K[i] = ((close[i] - lowest_low[i]) / (highest_high[i] - lowest_low[i])) * 100

    where ``lowest_low[i]`` is the minimum of ``low`` over the trailing
    ``k_period`` bars (the window ``low[i-k_period+1 : i+1]``) and
    ``highest_high[i]`` is the corresponding maximum of ``high``.

    **Zero-range guard** (Req 11.6):
    When ``highest_high[i] == lowest_low[i]`` (flat market, no price range),
    ``%K[i]`` is set to ``50.0`` to avoid a divide-by-zero.

    **%D** is the slow stochastic line:

        %D = SMA(%K, d_period)

    It reuses the existing ``sma()`` function from this module.

    **Warmup** (Req 11.4):

    - ``%K``: first ``k_period - 1`` positions are ``np.nan``.
    - ``%D``: first ``k_period + d_period - 2`` positions are ``np.nan``.
      (SMA adds a further ``d_period - 1`` NaN positions on top of %K's warmup.)

    **Bounds** (Req 11.5):
    All non-NaN ``%K`` and ``%D`` values lie in [0.0, 100.0].

    **Implementation** — fully vectorized using ``np.lib.stride_tricks.sliding_window_view``
    for the rolling high/low windows; no Python loop over array elements.

    GPU-readiness: outputs allocated with ``np.full_like`` referencing ``close``
    so that a CuPy substitution propagates the array backend type.

    Parameters
    ----------
    high : np.ndarray
        1-D float64 array of bar high prices.  Must not be modified.
    low : np.ndarray
        1-D float64 array of bar low prices.  Must not be modified.
    close : np.ndarray
        1-D float64 array of bar close prices.  Must not be modified.
    k_period : int
        Rolling window size for %K.  Must be >= 1.  Default 14.
    d_period : int
        SMA period for %D smoothing.  Must be >= 1.  Default 3.

    Returns
    -------
    tuple[np.ndarray, np.ndarray]
        ``(percent_k, percent_d)`` — two 1-D float64 arrays of the same
        length as the input arrays.

        ``percent_k``: NaN for positions 0 through ``k_period - 2``;
        values in [0.0, 100.0] from index ``k_period - 1`` onward.

        ``percent_d``: NaN for positions 0 through ``k_period + d_period - 3``;
        values in [0.0, 100.0] from index ``k_period + d_period - 2`` onward.

    Raises
    ------
    TypeError
        If ``k_period`` or ``d_period`` is not a plain ``int``
        (bool explicitly rejected for both).
    ValueError
        If ``k_period`` < 1, ``d_period`` < 1, or the input arrays
        have different lengths.

    Examples
    --------
    >>> import numpy as np
    >>> h = np.array([5., 6., 7., 8., 9.])
    >>> l = np.array([1., 2., 3., 4., 5.])
    >>> c = np.array([3., 5., 4., 6., 7.])
    >>> k, d = stochastic(h, l, c, k_period=3, d_period=2)
    >>> print(k)
    [nan nan 50. 66.66... 66.66...]
    """
    # --- Fail-fast parameter validation ---
    _validate_period(k_period, min_value=1, name="k_period")
    _validate_period(d_period, min_value=1, name="d_period")
    _validate_arrays_equal_length(high, low, close, names=["high", "low", "close"])

    n: int = len(high)

    # Allocate both outputs filled with NaN; use close as _like template.
    percent_k: NDArray[np.float64] = np.full_like(close, np.nan, dtype=np.float64)
    percent_d: NDArray[np.float64] = np.full_like(close, np.nan, dtype=np.float64)

    # Empty input or insufficient data for even one %K value.
    if n == 0 or n < k_period:
        return percent_k, percent_d

    # ----------------------------------------------------------------
    # Vectorized rolling highest-high and lowest-low
    # ----------------------------------------------------------------
    # sliding_window_view creates a (n - k_period + 1, k_period) view
    # without copying data.  axis=-1 max/min gives the rolling values.
    high_windows: NDArray[np.float64] = np.lib.stride_tricks.sliding_window_view(
        high, window_shape=k_period
    )  # shape: (n - k_period + 1, k_period)
    low_windows: NDArray[np.float64] = np.lib.stride_tricks.sliding_window_view(
        low, window_shape=k_period
    )  # shape: (n - k_period + 1, k_period)

    # Rolling max and min — np.nanmax/nanmin would silently ignore NaN;
    # we use np.max/min which propagate NaN faithfully (IEEE 754).
    highest_high: NDArray[np.float64] = np.max(high_windows, axis=1)  # shape: (n - k + 1,)
    lowest_low: NDArray[np.float64] = np.min(low_windows, axis=1)  # shape: (n - k + 1,)

    # The valid close values aligned with the windows
    close_valid: NDArray[np.float64] = close[k_period - 1 :]  # shape: (n - k + 1,)

    # ----------------------------------------------------------------
    # %K computation
    # ----------------------------------------------------------------
    # hh_range = highest_high - lowest_low
    # Where range == 0: set %K = 50.0 (Req 11.6)
    # Where range > 0:  %K = (close - lowest_low) / range * 100
    # NaN in any component propagates naturally via IEEE 754 arithmetic.
    hh_range: NDArray[np.float64] = highest_high - lowest_low

    # Compute a safe denominator to prevent a divide-by-zero RuntimeWarning
    # when np.where evaluates the division branch even for zero-range windows.
    # Replace exact-zero range with 1.0 for the division — the np.where mask
    # ensures those positions are overridden to 50.0 regardless of quotient.
    safe_range: NDArray[np.float64] = np.where(hh_range == 0.0, 1.0, hh_range)

    percent_k_valid: NDArray[np.float64] = np.where(
        hh_range == 0.0,
        50.0,
        (close_valid - lowest_low) / safe_range * 100.0,
    )

    # Embed into the full-length output array at the correct offset.
    percent_k[k_period - 1 :] = percent_k_valid

    # ----------------------------------------------------------------
    # %D = SMA of %K over d_period
    # ----------------------------------------------------------------
    # We cannot pass the full percent_k to sma() directly because the
    # leading NaN values in the warmup region would contaminate the
    # cumsum and produce all-NaN output.
    #
    # Instead, we extract the valid slice (from index k_period-1 onward),
    # compute SMA on that slice, then re-embed the result back into the
    # full-length percent_d array at the correct offset.
    #
    # The re-embedding offset is k_period-1 (same as percent_k's first valid
    # index).  sma() then applies its own warmup of (d_period-1) positions,
    # so the final first valid %D index in the full output is:
    #   (k_period - 1) + (d_period - 1) = k_period + d_period - 2
    # This matches Req 11.4 exactly.
    k_valid_slice: NDArray[np.float64] = percent_k[k_period - 1 :]
    d_valid_slice: NDArray[np.float64] = sma(k_valid_slice, d_period)
    percent_d[k_period - 1 :] = d_valid_slice

    return percent_k, percent_d


# ---------------------------------------------------------------------------
# Session-aware indicators
# ---------------------------------------------------------------------------


def vwap(
    price: NDArray[np.float64],
    volume: NDArray[np.float64],
    session_start_indices: NDArray[np.intp] | None = None,
) -> NDArray[np.float64]:
    """Compute the Volume-Weighted Average Price with intra-session resets.

    **Formula** (universal invariant, Req 12.3):

        VWAP[i] = cumsum(price * volume)[since most-recent session start]
                  / cumsum(volume)[since most-recent session start]

    **Session boundaries** (Req 12.1, Req 12.2):

    Index 0 is always an implicit session start.  ``session_start_indices``
    may additionally designate any subset of indices where a new session
    begins.  When a session-start index equals 0 it is simply a no-op
    (already implicit).  At each session boundary the cumulative sums reset
    to zero before the first bar of the new session is accumulated.

    **Zero-volume handling** (Req 12.4, Req 12.5):

    - If ``volume[i] == 0`` **and** a valid VWAP exists from a prior bar
      within the same session, carry that prior VWAP forward.
    - If ``volume[i] == 0`` **and** no prior VWAP exists (first bar of a
      session), return ``np.nan`` for that position.

    **``session_start_indices=None`` or empty** (Req 12.7):

    The entire array is treated as a single session starting at index 0.

    **Vectorized implementation** (Req 12.6):

    No Python loop iterates over array elements.  The per-session cumulative
    sums are computed by:

    1. Building a session-label array via ``np.cumsum`` on a binary
       indicator mask (1 at each session start, 0 elsewhere).
    2. Using ``np.unique`` to iterate over the small set of distinct session
       labels (O(S) outer iterations, where S is the number of sessions —
       much less than N).
    3. For each session, slicing the sub-array and applying ``np.cumsum``
       on the slice — no element-level Python loop.

    **NaN propagation**:

    NaN in ``price`` or ``volume`` propagates naturally through the
    cumulative sum arithmetic (IEEE 754).  A NaN volume is distinct from a
    *zero* volume — the zero-volume carry-forward logic only activates when
    ``volume[i] == 0.0`` exactly.

    GPU-readiness: output allocated with ``np.full_like`` referencing
    ``price`` so that a CuPy array substitution preserves the array backend
    type.  All intermediate arrays use ``np.empty_like`` / ``np.full_like``
    or NumPy ufuncs that are CuPy-compatible.

    Parameters
    ----------
    price : np.ndarray
        1-D float64 array of prices (typically ``(high + low + close) / 3``
        or simply ``close``).  Must not be modified.
    volume : np.ndarray
        1-D float64 array of bar volumes.  Same length as ``price``.
        Must not be modified.
    session_start_indices : np.ndarray | None
        1-D integer array of array positions where new sessions begin.
        Index 0 is always an implicit session start regardless.
        ``None`` or an empty array → treat the entire array as one session.

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as ``price``.
        ``np.nan`` where insufficient volume prevents computation.
        Valid VWAP values at all other positions.

    Raises
    ------
    ValueError
        If ``price`` and ``volume`` have different lengths, or if any value
        in ``session_start_indices`` is negative or >= ``len(price)``.

    Examples
    --------
    >>> import numpy as np
    >>> vwap(np.array([10., 11., 12.]), np.array([100., 200., 150.]), None)
    array([10.        , 10.66666667, 11.        ])
    """
    # ----------------------------------------------------------------
    # Fail-fast validation
    # ----------------------------------------------------------------
    _validate_arrays_equal_length(price, volume, names=["price", "volume"])

    n: int = len(price)

    # Allocate output filled with NaN; use price as _like template for
    # GPU-readiness (CuPy array substitution preserves backend type).
    out: NDArray[np.float64] = np.full_like(price, np.nan, dtype=np.float64)

    # Empty input — return empty output immediately.
    if n == 0:
        return out

    # ----------------------------------------------------------------
    # Normalise session_start_indices
    # ----------------------------------------------------------------
    # Convert None / empty array to a canonical integer array containing
    # only the implicit session start at index 0.
    if session_start_indices is None or len(session_start_indices) == 0:
        _session_starts: NDArray[np.intp] = np.array([0], dtype=np.intp)
    else:
        _session_starts = np.asarray(session_start_indices, dtype=np.intp)

        # Bounds validation: all values must be in [0, n-1] (Req 12.9).
        if np.any(_session_starts < 0):
            bad_val: int = int(_session_starts[_session_starts < 0][0])
            raise ValueError(
                f"session_start_indices contains a negative index: {bad_val}. All indices must be non-negative."
            )
        if np.any(_session_starts >= n):
            bad_val = int(_session_starts[_session_starts >= n][0])
            raise ValueError(
                f"session_start_indices contains out-of-bounds index {bad_val}. All indices must be < len(price) ({n})."
            )

        # Ensure index 0 is always present so the label array always starts
        # with a boundary at position 0.  np.unique also deduplicates and
        # sorts, which is required for the session-label construction below.
        _session_starts = np.unique(np.concatenate((np.array([0], dtype=np.intp), _session_starts)))

    # ----------------------------------------------------------------
    # Build per-session cumulative VWAP via session-label vectorization
    # ----------------------------------------------------------------
    # Construct a binary mask: 1 at each session start, 0 elsewhere.
    # np.cumsum of this mask produces a monotonically non-decreasing
    # session-label array (label 1 for session 0, label 2 for session 1, …).
    #
    # This step is O(N) and uses no Python loop over elements.
    boundary_mask: NDArray[np.intp] = np.zeros(n, dtype=np.intp)
    boundary_mask[_session_starts] = 1
    session_labels: NDArray[np.intp] = np.cumsum(boundary_mask)  # values 1, 2, 3, …

    # Compute the price*volume product once for all sessions.
    pv: NDArray[np.float64] = price * volume  # shape (n,)

    # Iterate over unique session labels (outer loop is O(S), not O(N)).
    # For each session we compute cumulative sums on the sub-slice and
    # embed the results back into the full output array.
    for label in np.unique(session_labels):
        # Boolean mask selecting the positions belonging to this session.
        mask: NDArray[np.bool_] = session_labels == label
        # Session-local indices (used for slicing into contiguous views).
        idx: NDArray[np.intp] = np.where(mask)[0]  # sorted ascending

        sess_vol: NDArray[np.float64] = volume[idx]  # shape (k,)
        sess_pv: NDArray[np.float64] = pv[idx]  # shape (k,)

        cum_vol: NDArray[np.float64] = np.cumsum(sess_vol)  # running volume sum
        cum_pv: NDArray[np.float64] = np.cumsum(sess_pv)  # running price*vol sum

        # Raw VWAP for this session (NaN where cum_vol == 0).
        # IEEE 754: 0/0 = NaN, x/0 = ±inf — we handle the zero-volume
        # carry-forward below, so we accept NaN here as the interim value.
        with np.errstate(invalid="ignore", divide="ignore"):
            raw_vwap: NDArray[np.float64] = cum_pv / cum_vol  # shape (k,)

        # ---- Zero-volume carry-forward (Req 12.4, Req 12.5) ----
        # When a bar has zero volume:
        #   - If a prior valid VWAP exists within the session → carry it forward.
        #   - If no prior VWAP (first bar of session) → leave as NaN.
        #
        # Implementation: forward-fill NaN values produced by zero-cumvol.
        # We use np.maximum.accumulate on the index of the last valid value —
        # a fully vectorized O(k) operation with no Python loop over elements.
        #
        # Step 1: identify positions that are NOT NaN (have valid VWAP).
        valid_mask: NDArray[np.bool_] = ~np.isnan(raw_vwap)

        if np.any(valid_mask):
            # Step 2: for each position, find the index of the last valid
            # value at or before it.  If no valid value precedes a position
            # (i.e., it is NaN because the very first bar(s) have zero
            # volume), leave it as NaN.
            k: int = len(sess_vol)
            indices: NDArray[np.intp] = np.arange(k, dtype=np.intp)

            # Replace invalid positions with -1 (sentinel: no valid value yet).
            last_valid: NDArray[np.intp] = np.where(valid_mask, indices, -1).astype(np.intp)
            # Forward-propagate the last valid index via cumulative maximum.
            last_valid = np.maximum.accumulate(last_valid)

            # Positions where last_valid == -1 have no preceding valid VWAP
            # → stay NaN.  All others take raw_vwap[last_valid[j]].
            filled_vwap: NDArray[np.float64] = np.where(
                last_valid >= 0,
                raw_vwap[np.maximum(last_valid, 0)],  # safe indexing: -1 → 0 (guarded by where)
                np.nan,
            )
        else:
            # Every bar in this session has zero (or NaN) volume — all NaN.
            filled_vwap = raw_vwap  # already all-NaN

        # Embed session VWAP values back into the full output array.
        out[idx] = filled_vwap

    return out


def obv(close: NDArray[np.float64], volume: NDArray[np.float64]) -> NDArray[np.float64]:
    """Compute the On-Balance Volume indicator.

    OBV is a cumulative volume-flow indicator that adds or subtracts each
    bar's volume based on whether the close price rose, fell, or was
    unchanged compared with the previous bar.

    **Formula** (Req 13.1-13.5):

        OBV[0] = volume[0]                          (no prior bar)
        OBV[i] = OBV[i-1] + volume[i]   if close[i] > close[i-1]
        OBV[i] = OBV[i-1] - volume[i]   if close[i] < close[i-1]
        OBV[i] = OBV[i-1]               if close[i] == close[i-1]

    **Vectorized implementation**:

    Direction is computed as ``np.sign(np.diff(close))``, which yields:
    - ``+1`` for up bars (close rose)
    - ``-1`` for down bars (close fell)
    - ``0`` for flat bars (close unchanged)

    Signed volume increments are then ``direction * volume[1:]``, and the
    full OBV series is the cumulative sum of the array
    ``[volume[0], signed_vol[0], signed_vol[1], ..., signed_vol[n-2]]``.

    No Python loop over array elements — fully vectorized via
    ``np.sign``, ``np.diff``, and ``np.cumsum``.

    **Empty input** (Req 13.7):
    When either input array is empty (length 0), the function returns an
    empty ``np.ndarray`` (dtype float64, length 0) immediately.

    **Length validation** (Req 13.6):
    Both arrays must share the same length; validated via
    ``_validate_arrays_equal_length``.

    **NaN propagation**:
    ``np.sign`` treats ``NaN`` as ``NaN`` (it is not ``> 0``, ``< 0``, or
    ``== 0``), so ``np.sign(NaN) == NaN``.  Multiplying NaN by a volume
    value yields NaN, which then propagates through ``np.cumsum`` — every
    OBV value from that position onward becomes NaN (IEEE 754 arithmetic).

    GPU-readiness: output allocated with ``np.empty_like`` referencing
    ``close`` so that a CuPy array substitution preserves the array
    backend type.

    Parameters
    ----------
    close : np.ndarray
        1-D float64 array of bar close prices.  Must not be modified.
    volume : np.ndarray
        1-D float64 array of bar volumes.  Same length as ``close``.
        Must not be modified.

    Returns
    -------
    np.ndarray
        1-D float64 array of the same length as ``close`` containing the
        cumulative On-Balance Volume.  If both inputs are empty, returns
        an empty float64 array of length 0.

    Raises
    ------
    ValueError
        If ``close`` and ``volume`` have different lengths.

    Examples
    --------
    >>> import numpy as np
    >>> obv(np.array([10., 11., 10., 12.]), np.array([100., 200., 150., 300.]))
    array([ 100.,  300.,  150.,  450.])
    """
    # ----------------------------------------------------------------
    # Fail-fast validation
    # ----------------------------------------------------------------
    _validate_arrays_equal_length(close, volume, names=["close", "volume"])

    n: int = len(close)

    # Empty input — return empty float64 array immediately (Req 13.7).
    # Use np.empty_like with dtype override for GPU-readiness.
    if n == 0:
        return np.empty_like(close, dtype=np.float64)

    # ----------------------------------------------------------------
    # Vectorized OBV computation
    # ----------------------------------------------------------------
    # Step 1: price direction for bars 1..n-1 (length n-1).
    #   np.sign(np.diff(close)):
    #     +1  → close rose  → add volume
    #     -1  → close fell  → subtract volume
    #      0  → close flat  → no change (0 * volume = 0)
    # np.sign propagates NaN faithfully (IEEE 754).
    direction: NDArray[np.float64] = np.sign(np.diff(close))  # shape (n-1,)

    # Step 2: signed volume increments for bars 1..n-1.
    signed_vol: NDArray[np.float64] = direction * volume[1:]  # shape (n-1,)

    # Step 3: build the full increment array:
    #   [volume[0], signed_vol[0], signed_vol[1], ..., signed_vol[n-2]]
    # Then np.cumsum gives the running OBV.
    #
    # Concatenation is O(N) and produces exactly one intermediate copy.
    # np.cumsum is also O(N) with a single pass.
    increments: NDArray[np.float64] = np.concatenate((volume[:1], signed_vol))  # shape (n,)

    return np.cumsum(increments)

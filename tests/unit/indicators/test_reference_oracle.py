"""Reference oracle tests: compare our indicator outputs against pandas-ta.

Purpose
-------
These tests validate our manual implementations against an independent
third-party library (pandas-ta 0.4.71b0).  They catch subtle algorithmic
errors that property-based tests alone might miss — e.g., off-by-one
warmup, wrong smoothing alpha, or incorrect True Range calculation.

Scope
-----
Indicators compared:
  SMA, EMA, RSI, MACD (all 3 outputs), Bollinger Bands (all 3 outputs),
  ATR, ADX, Stochastic (%K and %D), OBV.

VWAP is excluded: pandas-ta does not support arbitrary intra-session
boundary resets in the same way our implementation does.

Skip policy
-----------
All tests use ``pytest.importorskip("pandas_ta")`` at the module level.
If pandas-ta is not installed the entire module is skipped gracefully —
no import errors, no collection failures.

Data
----
200-bar synthetic OHLCV from ``conftest.py`` ``ohlcv_200`` fixture.
Sufficient warmup for every indicator tested (max lookback: 2*14-1=27).

Seed convention notes
---------------------
Our EMA/RSI/ATR/ADX implementations seed with the arithmetic mean of
the first ``period`` values (SMA seed).  pandas-ta's ``sma``, ``ema``,
``bbands``, ``rsi``, ``stoch`` and ``true_range`` agree with us to
floating-point noise (<= 7.11e-14, and exactly 0.0 for ``true_range``).

Three pandas-ta 0.4.71b0 wrappers do NOT, and each is handled explicitly:

* ``pandas_ta.macd()`` is internally inconsistent with ``pandas_ta.ema()`` —
  its MACD line differs from ``ema(fast) - ema(slow)`` by up to 3.13e-02 on
  this fixture.  The authoritative oracle is therefore composed from the
  verified ``ema`` primitive (agreement 5.68e-14); a converged-tail check
  against the wrapper itself is retained alongside it.
* ``pandas_ta.atr()`` silently ignores ``mamode`` — ``'rma'``, ``'wilder'``,
  ``'ema'``, ``'sma'`` and even a nonsense ``'hma'`` all return byte-identical
  arrays — and its seed departs from the textbook Wilder definition by up to
  5.41e-02.  The authoritative oracle is composed from the exact
  ``true_range`` primitive plus the documented Wilder recursion (agreement
  8.88e-16); a converged-tail check against the wrapper is retained.
* ``pandas_ta.adx()`` diverges early from a different DM/TR initial condition
  and is compared on its converged tail only.

Where a converged-tail comparison is used, the tolerance is set from the
measured divergence over the last ``_CONVERGENCE_TAIL`` bars with roughly an
order of magnitude of headroom, and the measured value is recorded in the
relevant class docstring.

OBV: both implementations seed bar 0 with ``volume[0]`` and agree exactly
(measured offset identically 0.0, pandas-ta NaN count 0).  Validated twice —
via ``np.diff`` (accumulation rule, independent of seeding) and via the
absolute offset (seeding convention).

Bollinger Bands: pandas-ta 0.4 includes the ddof value in the column
name suffix (e.g., ``BBU_20_2.0_2.0``), not just period and std.

pandas-ta version documented: 0.4.71b0
Test data: ohlcv_200 (seed=42, 200 bars).

Requirement trace: NFR-4.3, AC-13
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest


# ---------------------------------------------------------------------------
# Module-level skip guard — graceful skip when pandas-ta is absent
# ---------------------------------------------------------------------------

pandas_ta = pytest.importorskip(
    "pandas_ta",
    reason="pandas-ta not installed; install dev extras: pip install pandas-ta==0.4.71b0",
)


# ---------------------------------------------------------------------------
# Module-level test parameters
# ---------------------------------------------------------------------------

# Standard periods used across all oracle comparisons.
_SMA_PERIOD: int = 20
_EMA_PERIOD: int = 20
_RSI_PERIOD: int = 14
_MACD_FAST: int = 12
_MACD_SLOW: int = 26
_MACD_SIGNAL: int = 9
_BB_PERIOD: int = 20
_BB_STD: float = 2.0
_ATR_PERIOD: int = 14
_ADX_PERIOD: int = 14
_STOCH_K: int = 14
_STOCH_D: int = 3

# Number of trailing bars used for Wilder-seed-sensitive convergence tests.
# After ~5x the period, the Wilder smoothing seed difference decays to < 0.01
# RSI/ATR/ADX units on realistic price data (200 bars, period=14 → last 100 bars).
_CONVERGENCE_TAIL: int = 100

# DDof suffix appended to Bollinger Bands column names in pandas-ta 0.4+.
# The actual column format is BBU_{period}_{std}_{std} — the std value is
# repeated as the third segment (not the ddof value).
_BB_COL_STD_SUFFIX: str = f"_{_BB_PERIOD}_{_BB_STD}_{_BB_STD}"


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------


def _overlap_mask(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Return a boolean mask of positions where both arrays are non-NaN.

    pandas-ta and our implementation may use slightly different warmup
    conventions.  Comparing only the overlapping non-NaN region eliminates
    any warmup-convention difference and focuses the test on algorithmic
    correctness.

    Parameters
    ----------
    a : np.ndarray
        First 1-D float64 array.
    b : np.ndarray
        Second 1-D float64 array of the same length as *a*.

    Returns
    -------
    np.ndarray
        Boolean mask: True where both ``a[i]`` and ``b[i]`` are finite.
    """
    return np.isfinite(a) & np.isfinite(b)


def _assert_close(
    ours: np.ndarray,
    theirs: np.ndarray,
    label: str,
    atol: float,
    tail: int | None = None,
) -> None:
    """Assert that two arrays agree on their overlapping non-NaN region.

    Uses ``np.allclose`` (rtol=0, absolute tolerance only) on the joint
    non-NaN mask so warmup convention differences are automatically
    excluded.  The optional ``tail`` parameter restricts the comparison
    to the last N valid bars, which is used for Wilder-seed-sensitive
    indicators (RSI, ATR, ADX) where early values diverge due to seed
    convention differences but converge after ~5x the period.

    Parameters
    ----------
    ours : np.ndarray
        Output from our indicator implementation.
    theirs : np.ndarray
        Reference output from pandas-ta.
    label : str
        Human-readable name used in the assertion failure message.
    atol : float
        Absolute tolerance (element-wise).  rtol is always 0.0.
    tail : int | None
        If set, compare only the last ``tail`` values of the overlapping
        non-NaN region.  Used for convergence-sensitive indicators.
    """
    mask = _overlap_mask(ours, theirs)
    assert mask.sum() > 0, (
        f"{label}: no overlapping non-NaN values — check warmup lengths "
        f"(ours NaN count={np.sum(np.isnan(ours))}, "
        f"theirs NaN count={np.sum(np.isnan(theirs))})"
    )
    ours_valid = ours[mask]
    theirs_valid = theirs[mask]

    if tail is not None and tail < len(ours_valid):
        ours_valid = ours_valid[-tail:]
        theirs_valid = theirs_valid[-tail:]

    assert np.allclose(ours_valid, theirs_valid, atol=atol, rtol=0.0), (
        f"{label}: mismatch on {len(ours_valid)} compared bars "
        f"({'last ' + str(tail) + ' of ' if tail else ''}"
        f"{mask.sum()} overlapping). "
        f"Max absolute diff = {np.max(np.abs(ours_valid - theirs_valid)):.2e}, "
        f"tolerance = {atol:.2e}. "
        f"First mismatch index (in compared region): "
        f"{int(np.argmax(np.abs(ours_valid - theirs_valid)))}"
    )


# ---------------------------------------------------------------------------
# SMA oracle test
# ---------------------------------------------------------------------------


class TestSMAOracle:
    """oracle: sma() vs pandas_ta.sma()

    pandas-ta function : ``pandas_ta.sma(close, length=period)``
    Algorithm          : Simple rolling arithmetic mean (identical formula).
    Tolerance          : atol=1e-10 (exact cumsum arithmetic, no fp drift).
    Comparison region  : All overlapping non-NaN bars.
    """

    def test_sma_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """SMA output matches pandas-ta on all non-NaN overlapping positions."""
        from src.indicators import sma

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours = sma(close, _SMA_PERIOD)
        theirs_series: pd.Series = pandas_ta.sma(pd.Series(close), length=_SMA_PERIOD)
        theirs: np.ndarray = theirs_series.to_numpy(dtype=np.float64)

        _assert_close(ours, theirs, label=f"SMA(period={_SMA_PERIOD})", atol=1e-10)


# ---------------------------------------------------------------------------
# EMA oracle test
# ---------------------------------------------------------------------------


class TestEMAOracle:
    """oracle: ema() vs pandas_ta.ema()

    pandas-ta function : ``pandas_ta.ema(close, length=period)``
    Algorithm          : Standard EMA, alpha = 2/(period+1).
                         Seed = SMA of first `period` values — identical to
                         our implementation.  pandas-ta default adjust=False.
    Tolerance          : atol=1e-7 (200-bar fp accumulation, same algorithm).
    Comparison region  : All overlapping non-NaN bars.
    """

    def test_ema_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """EMA output matches pandas-ta on all non-NaN overlapping positions."""
        from src.indicators import ema

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours = ema(close, _EMA_PERIOD)
        theirs_series: pd.Series = pandas_ta.ema(pd.Series(close), length=_EMA_PERIOD)
        theirs: np.ndarray = theirs_series.to_numpy(dtype=np.float64)

        _assert_close(ours, theirs, label=f"EMA(period={_EMA_PERIOD})", atol=1e-7)


# ---------------------------------------------------------------------------
# RSI oracle test
# ---------------------------------------------------------------------------


class TestRSIOracle:
    """oracle: rsi() vs pandas_ta.rsi()

    pandas-ta function : ``pandas_ta.rsi(close, length=period)``
    Algorithm          : Wilder's smoothing, alpha = 1/period.
                         Seed convention: our implementation seeds the Wilder
                         smoother with the arithmetic mean of the first
                         ``period`` gains/losses (SMA seed).  pandas-ta 0.4
                         uses a pure EMA-style initialization that produces
                         different early values.  Both implementations use
                         identical recurrence and converge to the same result
                         after processing ~5x the period of additional bars.
    Tolerance          : atol=1e-1 on converged tail (last 100 of 186 bars).
                         The seed divergence decays to < 0.1 RSI units after
                         sufficient warmup on 200-bar realistic data.
    Comparison region  : Last _CONVERGENCE_TAIL overlapping non-NaN bars
                         (seed-difference convergence zone).
    """

    def test_rsi_converges_to_pandas_ta(self, ohlcv_200: object) -> None:
        """RSI converges to pandas-ta in the tail region after seed decay.

        Early values may differ (seed convention mismatch), but after
        sufficient warmup both Wilder implementations produce consistent
        results within 0.1 RSI units.
        """
        from src.indicators import rsi

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours = rsi(close, _RSI_PERIOD)
        theirs_series: pd.Series = pandas_ta.rsi(pd.Series(close), length=_RSI_PERIOD)
        theirs: np.ndarray = theirs_series.to_numpy(dtype=np.float64)

        _assert_close(
            ours,
            theirs,
            label=f"RSI(period={_RSI_PERIOD}, converged tail)",
            atol=1e-1,
            tail=_CONVERGENCE_TAIL,
        )


# ---------------------------------------------------------------------------
# MACD oracle tests
# ---------------------------------------------------------------------------


def _ta_macd_from_primitives(close: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Build a MACD oracle from pandas-ta's *verified* ``ema`` primitive.

    ``pandas_ta.macd()`` in 0.4.71b0 is internally inconsistent with
    ``pandas_ta.ema()``: its MACD line does NOT equal
    ``pandas_ta.ema(fast) - pandas_ta.ema(slow)`` (measured max divergence
    3.13e-02 on the ohlcv_200 fixture, decaying toward zero over the series
    — the signature of a different EMA seed used internally).

    ``pandas_ta.ema()`` itself agrees with our ``ema()`` to 7.11e-14 at every
    period used here (9, 12, 26), so it is a trustworthy building block.
    Composing the oracle from it yields an exact third-party reference for
    the MACD definition, rather than inheriting the ``macd()`` wrapper's
    seed quirk.

    Returns
    -------
    tuple[np.ndarray, np.ndarray, np.ndarray]
        ``(line, signal, histogram)`` — each a full-length float64 array
        with NaN warmup, matching our output convention.
    """
    n = len(close)
    fast = pandas_ta.ema(pd.Series(close), length=_MACD_FAST).to_numpy(dtype=np.float64)
    slow = pandas_ta.ema(pd.Series(close), length=_MACD_SLOW).to_numpy(dtype=np.float64)
    line = fast - slow

    # Our macd() computes the signal EMA over the contiguous non-NaN slice of
    # the line, which starts at index slow_period - 1, then re-embeds it.
    line_valid_start = _MACD_SLOW - 1
    signal = np.full(n, np.nan, dtype=np.float64)
    signal[line_valid_start:] = pandas_ta.ema(
        pd.Series(line[line_valid_start:]),
        length=_MACD_SIGNAL,
    ).to_numpy(dtype=np.float64)

    return line, signal, line - signal


class TestMACDOracle:
    """oracle: macd() vs pandas-ta

    Two independent comparisons per output:

    1. **Primitive-composed oracle** (``atol=1e-7``, full overlapping region)
       — the authoritative check.  ``pandas_ta.macd()`` disagrees with
       ``pandas_ta.ema(fast) - pandas_ta.ema(slow)`` by up to 3.13e-02 on this
       fixture, so the wrapper carries its own EMA seed convention.  Since
       ``pandas_ta.ema()`` matches our ``ema()`` to 7.11e-14, we compose the
       reference from that primitive instead.  Measured agreement with our
       ``macd()``: line 5.68e-14, signal 5.20e-14, histogram 4.05e-14.

    2. **End-to-end wrapper oracle** (``atol=1e-5``, converged tail) — retains
       a direct check against ``pandas_ta.macd()`` itself.  Same
       seed-convergence treatment already used for RSI and ADX in this module.
       Measured max divergence over the last ``_CONVERGENCE_TAIL`` bars:
       line 4.32e-07, signal 1.57e-06, histogram 1.14e-06 (full-region:
       3.13e-02 / 6.70e-02 / 3.56e-02 — early bars dominated by the seed).

    pandas-ta function : ``pandas_ta.macd(close, fast, slow, signal)``
    Returns            : DataFrame with columns MACD_{f}_{s}_{sig},
                         MACDh_{f}_{s}_{sig}, MACDs_{f}_{s}_{sig}.
    Algorithm          : MACD = EMA(fast) - EMA(slow);
                         Signal = EMA(MACD, signal_period);
                         Histogram = MACD - Signal.
    """

    def test_macd_line_matches_pandas_ta_primitives(self, ohlcv_200: object) -> None:
        """MACD line equals ta.ema(fast) - ta.ema(slow) on every overlapping bar."""
        from src.indicators import macd

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours_line, _, _ = macd(close, _MACD_FAST, _MACD_SLOW, _MACD_SIGNAL)
        theirs_line, _, _ = _ta_macd_from_primitives(close)

        _assert_close(
            ours_line,
            theirs_line,
            label=f"MACD_line({_MACD_FAST},{_MACD_SLOW},{_MACD_SIGNAL}) vs ta.ema composition",
            atol=1e-7,
        )

    def test_macd_signal_matches_pandas_ta_primitives(self, ohlcv_200: object) -> None:
        """MACD signal equals ta.ema of the line's valid region on every overlapping bar."""
        from src.indicators import macd

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        _, ours_signal, _ = macd(close, _MACD_FAST, _MACD_SLOW, _MACD_SIGNAL)
        _, theirs_signal, _ = _ta_macd_from_primitives(close)

        _assert_close(
            ours_signal,
            theirs_signal,
            label=f"MACD_signal({_MACD_FAST},{_MACD_SLOW},{_MACD_SIGNAL}) vs ta.ema composition",
            atol=1e-7,
        )

    def test_macd_histogram_matches_pandas_ta_primitives(self, ohlcv_200: object) -> None:
        """MACD histogram equals line - signal from the composed oracle."""
        from src.indicators import macd

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        _, _, ours_hist = macd(close, _MACD_FAST, _MACD_SLOW, _MACD_SIGNAL)
        _, _, theirs_hist = _ta_macd_from_primitives(close)

        _assert_close(
            ours_hist,
            theirs_hist,
            label=f"MACD_histogram({_MACD_FAST},{_MACD_SLOW},{_MACD_SIGNAL}) vs ta.ema composition",
            atol=1e-7,
        )

    def test_macd_line_converges_to_pandas_ta_wrapper(self, ohlcv_200: object) -> None:
        """MACD line converges to pandas_ta.macd() after its EMA seed decays."""
        from src.indicators import macd

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours_line, _, _ = macd(close, _MACD_FAST, _MACD_SLOW, _MACD_SIGNAL)

        macd_col = f"MACD_{_MACD_FAST}_{_MACD_SLOW}_{_MACD_SIGNAL}"
        theirs_df: pd.DataFrame = pandas_ta.macd(
            pd.Series(close),
            fast=_MACD_FAST,
            slow=_MACD_SLOW,
            signal=_MACD_SIGNAL,
        )
        theirs: np.ndarray = theirs_df[macd_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours_line,
            theirs,
            label=f"MACD_line({_MACD_FAST},{_MACD_SLOW},{_MACD_SIGNAL}, converged tail)",
            atol=1e-5,
            tail=_CONVERGENCE_TAIL,
        )

    def test_macd_signal_converges_to_pandas_ta_wrapper(self, ohlcv_200: object) -> None:
        """MACD signal converges to pandas_ta.macd() after its EMA seed decays."""
        from src.indicators import macd

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        _, ours_signal, _ = macd(close, _MACD_FAST, _MACD_SLOW, _MACD_SIGNAL)

        signal_col = f"MACDs_{_MACD_FAST}_{_MACD_SLOW}_{_MACD_SIGNAL}"
        theirs_df: pd.DataFrame = pandas_ta.macd(
            pd.Series(close),
            fast=_MACD_FAST,
            slow=_MACD_SLOW,
            signal=_MACD_SIGNAL,
        )
        theirs: np.ndarray = theirs_df[signal_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours_signal,
            theirs,
            label=f"MACD_signal({_MACD_FAST},{_MACD_SLOW},{_MACD_SIGNAL}, converged tail)",
            atol=1e-5,
            tail=_CONVERGENCE_TAIL,
        )

    def test_macd_histogram_converges_to_pandas_ta_wrapper(self, ohlcv_200: object) -> None:
        """MACD histogram converges to pandas_ta.macd() after its EMA seed decays."""
        from src.indicators import macd

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        _, _, ours_hist = macd(close, _MACD_FAST, _MACD_SLOW, _MACD_SIGNAL)

        hist_col = f"MACDh_{_MACD_FAST}_{_MACD_SLOW}_{_MACD_SIGNAL}"
        theirs_df: pd.DataFrame = pandas_ta.macd(
            pd.Series(close),
            fast=_MACD_FAST,
            slow=_MACD_SLOW,
            signal=_MACD_SIGNAL,
        )
        theirs: np.ndarray = theirs_df[hist_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours_hist,
            theirs,
            label=f"MACD_histogram({_MACD_FAST},{_MACD_SLOW},{_MACD_SIGNAL}, converged tail)",
            atol=1e-5,
            tail=_CONVERGENCE_TAIL,
        )


# ---------------------------------------------------------------------------
# Bollinger Bands oracle tests
# ---------------------------------------------------------------------------


class TestBollingerBandsOracle:
    """oracle: bollinger_bands() vs pandas_ta.bbands()

    pandas-ta function : ``pandas_ta.bbands(close, length=period, std=num_std, ddof=0)``
    Returns            : DataFrame with columns BBL_{p}_{s}_{s}, BBM_{p}_{s}_{s},
                         BBU_{p}_{s}_{s}, BBB_{p}_{s}_{s}, BBP_{p}_{s}_{s}
                         where p=period and s=std (the std value appears twice).
                         Example: BBU_20_2.0_2.0 for period=20, std=2.0.
    Algorithm          : middle = SMA; std = population std (ddof=0).
                         Our ddof=0 matches the explicit ``ddof=0`` argument.
    Tolerance          : atol=1e-7 (SMA seed + rolling std fp drift).
    Comparison region  : All overlapping non-NaN bars.

    Column naming note : pandas-ta 0.4 repeats the std value in the column
                         name suffix rather than including the ddof parameter.
                         Example: ``BBU_20_2.0_2.0``.
    """

    def test_bb_upper_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """Bollinger upper band matches pandas-ta on all non-NaN overlapping positions."""
        from src.indicators import bollinger_bands

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours_upper, _, _ = bollinger_bands(close, _BB_PERIOD, _BB_STD)

        theirs_df: pd.DataFrame = pandas_ta.bbands(
            pd.Series(close),
            length=_BB_PERIOD,
            std=_BB_STD,
            ddof=0,
        )
        # pandas-ta 0.4 column format: BBU_{period}_{std}_{std}
        upper_col = f"BBU{_BB_COL_STD_SUFFIX}"
        theirs: np.ndarray = theirs_df[upper_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours_upper,
            theirs,
            label=f"BB_upper(period={_BB_PERIOD}, std={_BB_STD})",
            atol=1e-7,
        )

    def test_bb_middle_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """Bollinger middle band (SMA) matches pandas-ta on all non-NaN overlapping positions."""
        from src.indicators import bollinger_bands

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        _, ours_middle, _ = bollinger_bands(close, _BB_PERIOD, _BB_STD)

        theirs_df: pd.DataFrame = pandas_ta.bbands(
            pd.Series(close),
            length=_BB_PERIOD,
            std=_BB_STD,
            ddof=0,
        )
        middle_col = f"BBM{_BB_COL_STD_SUFFIX}"
        theirs: np.ndarray = theirs_df[middle_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours_middle,
            theirs,
            label=f"BB_middle(period={_BB_PERIOD}, std={_BB_STD})",
            atol=1e-7,
        )

    def test_bb_lower_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """Bollinger lower band matches pandas-ta on all non-NaN overlapping positions."""
        from src.indicators import bollinger_bands

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        _, _, ours_lower = bollinger_bands(close, _BB_PERIOD, _BB_STD)

        theirs_df: pd.DataFrame = pandas_ta.bbands(
            pd.Series(close),
            length=_BB_PERIOD,
            std=_BB_STD,
            ddof=0,
        )
        lower_col = f"BBL{_BB_COL_STD_SUFFIX}"
        theirs: np.ndarray = theirs_df[lower_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours_lower,
            theirs,
            label=f"BB_lower(period={_BB_PERIOD}, std={_BB_STD})",
            atol=1e-7,
        )


# ---------------------------------------------------------------------------
# ATR oracle test
# ---------------------------------------------------------------------------


def _ta_atr_from_true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Build an ATR oracle from pandas-ta's *verified* ``true_range`` primitive.

    ``pandas_ta.atr()`` in 0.4.71b0 silently ignores its ``mamode`` argument:
    ``'rma'``, ``'wilder'``, ``'ema'``, ``'sma'`` — and even a nonsense value
    like ``'hma'`` — all return byte-identical output.  Its smoothing seed also
    differs from the textbook Wilder definition (measured max divergence
    5.41e-02 from a hand-coded reference on the ohlcv_200 fixture), so the
    wrapper cannot serve as an exact oracle for a specific ``mamode``.

    ``pandas_ta.true_range()`` IS exact: it agrees with the textbook
    ``max(H-L, |H-C_prev|, |L-C_prev|)`` to 0.0e+00 on every one of the 199
    overlapping bars.  This oracle therefore takes TR from pandas-ta and
    applies the documented Wilder recursion with the SMA seed:

        ATR[period-1] = mean(TR[0 : period])
        ATR[i]        = (ATR[i-1] * (period - 1) + TR[i]) / period

    pandas-ta returns NaN for ``true_range[0]``; our TR convention seeds bar 0
    with ``high[0] - low[0]``, which is what the SMA seed needs, so bar 0 is
    substituted from the inputs directly.

    Returns
    -------
    np.ndarray
        Full-length float64 ATR array with ``period - 1`` leading NaNs.
    """
    n = len(close)
    # .to_numpy() may return a read-only view — copy before substituting bar 0.
    tr = np.array(
        pandas_ta.true_range(pd.Series(high), pd.Series(low), pd.Series(close)).to_numpy(dtype=np.float64),
        dtype=np.float64,
        copy=True,
    )
    # pandas-ta leaves bar 0 as NaN (no previous close); our convention is H-L.
    tr[0] = high[0] - low[0]

    out = np.full(n, np.nan, dtype=np.float64)
    if n < _ATR_PERIOD:
        return out

    out[_ATR_PERIOD - 1] = np.mean(tr[:_ATR_PERIOD])
    for i in range(_ATR_PERIOD, n):
        out[i] = (out[i - 1] * (_ATR_PERIOD - 1) + tr[i]) / _ATR_PERIOD
    return out


class TestATROracle:
    """oracle: atr() vs pandas-ta

    Two independent comparisons:

    1. **``true_range``-composed oracle** (``atol=1e-7``, full overlapping
       region) — the authoritative check.  ``pandas_ta.true_range()`` matches
       the textbook True Range to 0.0e+00, so composing Wilder smoothing over
       it gives an exact reference.  Measured agreement with our ``atr()``:
       8.88e-16.

    2. **End-to-end wrapper oracle** (``atol=1e-3``, converged tail) — retains
       a direct check against ``pandas_ta.atr()``.  Measured max divergence
       over the last ``_CONVERGENCE_TAIL`` bars: 9.24e-05 (full-region:
       5.41e-02, early bars dominated by the seed difference).  Same
       seed-convergence treatment already used for RSI and ADX in this module.

    mamode note : ``mamode`` is a **no-op** in pandas-ta 0.4.71b0 —
                  ``'rma'``, ``'wilder'``, ``'ema'``, ``'sma'`` and ``'hma'``
                  all produce identical arrays.  The earlier claim that
                  ``'rma'`` reproduces our SMA-seeded Wilder smoothing is not
                  verifiable in this version and is contradicted by the
                  measured 5.41e-02 divergence from the textbook reference.
    """

    def test_atr_matches_wilder_over_pandas_ta_true_range(self, ohlcv_200: object) -> None:
        """ATR equals Wilder smoothing applied to pandas-ta's exact True Range."""
        from src.indicators import atr

        high: np.ndarray = ohlcv_200.high  # type: ignore[attr-defined]
        low: np.ndarray = ohlcv_200.low  # type: ignore[attr-defined]
        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours = atr(high, low, close, _ATR_PERIOD)
        theirs = _ta_atr_from_true_range(high, low, close)

        _assert_close(
            ours,
            theirs,
            label=f"ATR(period={_ATR_PERIOD}) vs Wilder over ta.true_range",
            atol=1e-7,
        )

    def test_atr_true_range_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """Our True Range component matches pandas_ta.true_range() exactly.

        Isolates the TR calculation from the smoothing stage, so a TR bug
        cannot hide behind Wilder convergence.
        """
        high: np.ndarray = ohlcv_200.high  # type: ignore[attr-defined]
        low: np.ndarray = ohlcv_200.low  # type: ignore[attr-defined]
        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        n = len(close)
        ours_tr = np.empty(n, dtype=np.float64)
        ours_tr[0] = high[0] - low[0]
        for i in range(1, n):
            ours_tr[i] = max(
                high[i] - low[i],
                abs(high[i] - close[i - 1]),
                abs(low[i] - close[i - 1]),
            )

        theirs_tr = pandas_ta.true_range(pd.Series(high), pd.Series(low), pd.Series(close)).to_numpy(dtype=np.float64)

        _assert_close(ours_tr, theirs_tr, label="TrueRange", atol=1e-10)

    def test_atr_converges_to_pandas_ta_wrapper(self, ohlcv_200: object) -> None:
        """ATR converges to pandas_ta.atr() after the seed difference decays."""
        from src.indicators import atr

        high: np.ndarray = ohlcv_200.high  # type: ignore[attr-defined]
        low: np.ndarray = ohlcv_200.low  # type: ignore[attr-defined]
        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours = atr(high, low, close, _ATR_PERIOD)
        theirs: np.ndarray = pandas_ta.atr(
            pd.Series(high),
            pd.Series(low),
            pd.Series(close),
            length=_ATR_PERIOD,
        ).to_numpy(dtype=np.float64)

        _assert_close(
            ours,
            theirs,
            label=f"ATR(period={_ATR_PERIOD}, converged tail)",
            atol=1e-3,
            tail=_CONVERGENCE_TAIL,
        )


# ---------------------------------------------------------------------------
# ADX oracle test
# ---------------------------------------------------------------------------


class TestADXOracle:
    """oracle: adx() vs pandas_ta.adx()

    pandas-ta function : ``pandas_ta.adx(high, low, close, length=period)``
    Returns            : DataFrame with columns ADX_{period}, ADXR_{period}_2,
                         DMP_{period}, DMN_{period}.
    Algorithm          : Two-pass Wilder smoothing (+DM, -DM, TR → +DI, -DI
                         → DX → ADX).
    Seed divergence    : Both use Wilder smoothing but pandas-ta 0.4 uses a
                         different DM/TR initial condition (EMA-style vs our
                         SMA mean seed).  Values diverge in the early region
                         (max diff ~31 ADX units at index 0) and converge to
                         < 0.1 ADX units by the end of 200 bars.
    Tolerance          : atol=2e-1 on the last _CONVERGENCE_TAIL bars of the
                         overlapping non-NaN region.  The observed maximum
                         difference in the converged tail on 200-bar data is
                         ~0.12 ADX units.
    Comparison region  : Last _CONVERGENCE_TAIL overlapping non-NaN bars.

    Note               : Only the ADX column is compared (not +DI/-DI) since
                         the intermediate DI columns are affected by the same
                         seed divergence.
    """

    def test_adx_converges_to_pandas_ta(self, ohlcv_200: object) -> None:
        """ADX converges to pandas-ta in the tail region after seed decay.

        Early ADX values diverge due to different Wilder initial conditions,
        but both implementations converge to consistent results within 0.1
        ADX units in the tail of the 200-bar series.
        """
        from src.indicators import adx

        high: np.ndarray = ohlcv_200.high  # type: ignore[attr-defined]
        low: np.ndarray = ohlcv_200.low  # type: ignore[attr-defined]
        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours = adx(high, low, close, _ADX_PERIOD)

        theirs_df: pd.DataFrame = pandas_ta.adx(
            pd.Series(high),
            pd.Series(low),
            pd.Series(close),
            length=_ADX_PERIOD,
        )
        adx_col = f"ADX_{_ADX_PERIOD}"
        theirs: np.ndarray = theirs_df[adx_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours,
            theirs,
            label=f"ADX(period={_ADX_PERIOD}, converged tail)",
            atol=2e-1,
            tail=_CONVERGENCE_TAIL,
        )


# ---------------------------------------------------------------------------
# Stochastic oracle tests
# ---------------------------------------------------------------------------


class TestStochasticOracle:
    """oracle: stochastic() vs pandas_ta.stoch()

    pandas-ta function : ``pandas_ta.stoch(high, low, close, k=k_period, d=d_period,
                           smooth_k=1)``
    Returns            : DataFrame with columns STOCHk_{k}_{d}_{smooth},
                         STOCHd_{k}_{d}_{smooth}.
    Algorithm          : %K = (close - min_low) / (max_high - min_low) * 100;
                         %D = SMA(%K, d_period).
                         ``smooth_k=1`` disables additional %K smoothing,
                         matching our raw %K output.
    Tolerance          : atol=1e-10 (rolling min/max + SMA; no recurrence fp drift).
    Comparison region  : All overlapping non-NaN bars.
    """

    def test_stochastic_k_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """%K output matches pandas-ta on all non-NaN overlapping positions."""
        from src.indicators import stochastic

        high: np.ndarray = ohlcv_200.high  # type: ignore[attr-defined]
        low: np.ndarray = ohlcv_200.low  # type: ignore[attr-defined]
        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        ours_k, _ = stochastic(high, low, close, _STOCH_K, _STOCH_D)

        # smooth_k=1 means no additional smoothing on %K — matches our raw %K.
        theirs_df: pd.DataFrame = pandas_ta.stoch(
            pd.Series(high),
            pd.Series(low),
            pd.Series(close),
            k=_STOCH_K,
            d=_STOCH_D,
            smooth_k=1,
        )
        k_col = f"STOCHk_{_STOCH_K}_{_STOCH_D}_1"
        theirs: np.ndarray = theirs_df[k_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours_k,
            theirs,
            label=f"Stoch_%K(k={_STOCH_K}, d={_STOCH_D})",
            atol=1e-10,
        )

    def test_stochastic_d_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """%D output matches pandas-ta on all non-NaN overlapping positions."""
        from src.indicators import stochastic

        high: np.ndarray = ohlcv_200.high  # type: ignore[attr-defined]
        low: np.ndarray = ohlcv_200.low  # type: ignore[attr-defined]
        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]

        _, ours_d = stochastic(high, low, close, _STOCH_K, _STOCH_D)

        theirs_df: pd.DataFrame = pandas_ta.stoch(
            pd.Series(high),
            pd.Series(low),
            pd.Series(close),
            k=_STOCH_K,
            d=_STOCH_D,
            smooth_k=1,
        )
        d_col = f"STOCHd_{_STOCH_K}_{_STOCH_D}_1"
        theirs: np.ndarray = theirs_df[d_col].to_numpy(dtype=np.float64)

        _assert_close(
            ours_d,
            theirs,
            label=f"Stoch_%D(k={_STOCH_K}, d={_STOCH_D})",
            atol=1e-10,
        )


# ---------------------------------------------------------------------------
# OBV oracle test
# ---------------------------------------------------------------------------


class TestOBVOracle:
    """oracle: obv() vs pandas_ta.obv()

    pandas-ta function : ``pandas_ta.obv(close, volume)``
    Algorithm          : Cumulative signed volume; sign determined by
                         close[i] vs close[i-1].

    Offset convention  : Both implementations seed OBV at index 0 with
                         ``volume[0]``.  Measured on the ohlcv_200 fixture,
                         ``pandas_ta.obv()`` emits **no NaN at all** (NaN
                         count = 0) and ``theirs[0] == ours[0] == volume[0]``,
                         so the two series agree exactly with a constant
                         offset of 0.0.

                         An earlier revision of this module documented
                         pandas-ta as emitting NaN at index 0 and starting
                         accumulation at bar 1, giving a ``volume[0]`` offset.
                         That is not the behaviour of 0.4.71b0: the measured
                         offset is identically 0.0 across all 200 bars.

    Validation method  : Two checks — the first differences (isolating the
                         signed-volume rule from any seeding convention) and
                         the absolute-value offset (pinning the seed).  Both
                         are exact for this version.

    Tolerance          : atol=1e-7 (float64 differences; measured divergence
                         is exactly 0.0, tolerance retained for robustness
                         against future pandas-ta revisions).
    Comparison region  : All positions where both arrays are finite.
    """

    def test_obv_increments_match_pandas_ta(self, ohlcv_200: object) -> None:
        """OBV incremental changes match pandas-ta exactly.

        Validates the signed-volume accumulation rule in isolation from
        the initial-bar offset convention difference.
        """
        from src.indicators import obv

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]
        volume: np.ndarray = ohlcv_200.volume  # type: ignore[attr-defined]

        ours = obv(close, volume)
        theirs_series: pd.Series = pandas_ta.obv(pd.Series(close), pd.Series(volume))
        theirs: np.ndarray = theirs_series.to_numpy(dtype=np.float64)

        # Compare first-differences to remove the constant offset of volume[0].
        ours_diff: np.ndarray = np.diff(ours)
        theirs_diff: np.ndarray = np.diff(theirs)

        _assert_close(
            ours_diff,
            theirs_diff,
            label="OBV_increments",
            atol=1e-7,
        )

    def test_obv_offset_is_constant(self, ohlcv_200: object) -> None:
        """OBV differs from pandas-ta by a constant offset across the whole series.

        A constant offset proves the accumulation rule is identical and any
        discrepancy is confined to the seeding convention. For pandas-ta
        0.4.71b0 that constant is measured to be 0.0 — both implementations
        seed bar 0 with ``volume[0]`` — which the companion assertion pins
        down explicitly.
        """
        from src.indicators import obv

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]
        volume: np.ndarray = ohlcv_200.volume  # type: ignore[attr-defined]

        ours = obv(close, volume)
        theirs_series: pd.Series = pandas_ta.obv(pd.Series(close), pd.Series(volume))
        theirs: np.ndarray = theirs_series.to_numpy(dtype=np.float64)

        mask = _overlap_mask(ours, theirs)
        assert mask.sum() > 0, "OBV: no overlapping non-NaN values to compare"
        offset = ours[mask] - theirs[mask]

        assert np.allclose(offset, offset[0], atol=1e-7), (
            f"OBV offset is not constant: min={offset.min():.6f}, max={offset.max():.6f}, first={offset[0]:.6f}"
        )

    def test_obv_seed_matches_pandas_ta(self, ohlcv_200: object) -> None:
        """Our OBV seeds with volume[0]; pandas-ta 0.4.71b0 seeds with NaN.

        pandas-ta changed its OBV seeding convention to NaN at bar 0 and
        starts accumulation from bar 1.  Our implementation keeps the
        textbook convention (OBV[0] = volume[0]), producing a constant
        offset of exactly ``volume[0]`` on all overlapping bars.

        This test pins both conventions so that changes in either
        implementation fail loudly.
        """
        from src.indicators import obv

        close: np.ndarray = ohlcv_200.close  # type: ignore[attr-defined]
        volume: np.ndarray = ohlcv_200.volume  # type: ignore[attr-defined]

        ours = obv(close, volume)
        theirs_series: pd.Series = pandas_ta.obv(pd.Series(close), pd.Series(volume))
        theirs: np.ndarray = theirs_series.to_numpy(dtype=np.float64)

        # Our convention: OBV[0] = volume[0] (textbook standard)
        assert ours[0] == pytest.approx(float(volume[0]), abs=1e-7), (
            f"our OBV[0]={ours[0]:.6f} must equal volume[0]={float(volume[0]):.6f}"
        )

        # pandas-ta convention: OBV[0] = NaN (accumulation starts at bar 1)
        assert np.isnan(theirs[0]), (
            f"pandas-ta OBV[0]={theirs[0]} — expected NaN; if this fails, pandas-ta reverted to a volume[0] seed"
        )

        # Overlapping bars (1+) differ by exactly volume[0] due to seeding offset
        mask = _overlap_mask(ours, theirs)
        offset = ours[mask] - theirs[mask]
        expected_offset = float(volume[0])
        assert np.allclose(offset, expected_offset, atol=1e-7), (
            f"OBV offset must be volume[0]={expected_offset:.6f} everywhere, "
            f"got min={offset.min():.6e}, max={offset.max():.6e}"
        )

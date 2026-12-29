"""Shared pytest fixtures for the indicators unit test suite.

Fixtures here are scoped to tests/unit/indicators/ only.
Canonical OHLCV arrays and DataFrames are defined here so every
indicator test file can reuse them without duplicating setup code.

Fixture inventory
-----------------
rng                 Deterministic Generator(seed=42) for all indicator tests.
ohlcv_50            Canonical synthetic OHLCV arrays with 50 bars.
ohlcv_200           Canonical synthetic OHLCV arrays with 200 bars.
ohlcv_10000         Canonical synthetic OHLCV arrays with 10 000 bars.
ohlcv_df_50         pd.DataFrame wrapping ohlcv_50 with canonical column names.
ohlcv_df_200        pd.DataFrame wrapping ohlcv_200 with canonical column names.
"""

from __future__ import annotations

from typing import NamedTuple

import numpy as np
import pandas as pd
import pytest


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


class OHLCVArrays(NamedTuple):
    """Container for a set of synthetic OHLCV numpy arrays.

    All five arrays are equal-length 1-D float64 arrays satisfying the
    physical constraints high >= close >= low and high >= open >= low at
    every bar.

    Attributes
    ----------
    open : np.ndarray
        Opening price array (dtype float64).
    high : np.ndarray
        High price array (dtype float64).  Always >= open and close.
    low : np.ndarray
        Low price array (dtype float64).  Always <= open and close.
    close : np.ndarray
        Closing price array (dtype float64).
    volume : np.ndarray
        Volume array (dtype float64, values >= 0).
    """

    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray


def _make_ohlcv(n: int, seed: int = 42) -> OHLCVArrays:
    """Generate physically-consistent synthetic OHLCV arrays of length *n*.

    Price series is built from a random walk starting at 100.0 so that
    prices are always positive.  The OHLC relationship is constructed to
    satisfy ``high >= max(open, close)`` and ``low <= min(open, close)``
    at every bar, mirroring real market data constraints.

    Parameters
    ----------
    n : int
        Number of bars to generate.
    seed : int
        RNG seed for reproducibility.  Default 42 matches the shared
        ``rng`` fixture seed.

    Returns
    -------
    OHLCVArrays
        Named tuple of five equal-length float64 arrays.
    """
    rng = np.random.default_rng(seed=seed)

    # Close prices: random walk starting at 100.0, min price 1.0
    daily_returns = rng.normal(loc=0.0, scale=0.01, size=n)
    close = np.maximum(100.0 * np.cumprod(1.0 + daily_returns), 1.0)

    # Open: previous close ± small gap, floored at 1.0
    open_ = np.empty_like(close)
    open_[0] = close[0] * (1.0 + rng.normal(0.0, 0.005))
    open_[1:] = close[:-1] * (1.0 + rng.normal(0.0, 0.005, size=n - 1))
    open_ = np.maximum(open_, 1.0)

    # Intrabar range: always positive
    bar_range = np.abs(rng.normal(loc=0.003, scale=0.002, size=n)) * close

    # High and low derived from the bar's open/close envelope
    bar_max = np.maximum(open_, close)
    bar_min = np.minimum(open_, close)
    high = bar_max + bar_range * rng.uniform(0.3, 0.7, size=n)
    low = np.maximum(bar_min - bar_range * rng.uniform(0.3, 0.7, size=n), 1.0)

    # Volume: log-normal, always positive
    volume = rng.lognormal(mean=10.0, sigma=0.5, size=n)

    return OHLCVArrays(
        open=open_.astype(np.float64),
        high=high.astype(np.float64),
        low=low.astype(np.float64),
        close=close.astype(np.float64),
        volume=volume.astype(np.float64),
    )


def _ohlcv_to_dataframe(arrays: OHLCVArrays) -> pd.DataFrame:
    """Convert an OHLCVArrays tuple to a canonical pd.DataFrame.

    The returned DataFrame uses the lowercase canonical column names
    required by system_standards.md §3 and ibkr_market_data.md §5:
    ``open``, ``high``, ``low``, ``close``, ``volume``.

    Parameters
    ----------
    arrays : OHLCVArrays
        Source arrays produced by _make_ohlcv().

    Returns
    -------
    pd.DataFrame
        DataFrame with five float64 columns.
    """
    return pd.DataFrame(
        {
            "open": arrays.open,
            "high": arrays.high,
            "low": arrays.low,
            "close": arrays.close,
            "volume": arrays.volume,
        }
    )


# ---------------------------------------------------------------------------
# Shared generator fixture
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def rng() -> np.random.Generator:
    """Deterministic random generator for all indicator tests.

    Fixed seed guarantees reproducibility across test runs.
    """
    return np.random.default_rng(seed=42)


# ---------------------------------------------------------------------------
# Synthetic OHLCV array fixtures — three standard sizes
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def ohlcv_50() -> OHLCVArrays:
    """Synthetic OHLCV arrays with 50 bars.

    Used for edge-case and short-warmup tests where a small dataset is
    sufficient to validate indicator warmup behaviour.
    """
    return _make_ohlcv(n=50, seed=42)


@pytest.fixture(scope="session")
def ohlcv_200() -> OHLCVArrays:
    """Synthetic OHLCV arrays with 200 bars.

    Standard medium-length dataset covering all indicator warmup periods
    (max lookback in the library is 2*period-1 for ADX with period=14,
    which requires 27 bars; 200 gives comfortable headroom).
    """
    return _make_ohlcv(n=200, seed=42)


@pytest.fixture(scope="session")
def ohlcv_10000() -> OHLCVArrays:
    """Synthetic OHLCV arrays with 10 000 bars.

    Used for performance benchmarks (NFR-1.1: <1 ms on 10 000 elements)
    and property-based tests that require large sample sizes.
    """
    return _make_ohlcv(n=10_000, seed=42)


# ---------------------------------------------------------------------------
# Canonical test DataFrame fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def ohlcv_df_50(ohlcv_50: OHLCVArrays) -> pd.DataFrame:
    """Canonical pd.DataFrame with 50 bars and lowercase OHLCV column names.

    Used for DataFrameAdapter tests and strategy-level indicator tests.
    """
    return _ohlcv_to_dataframe(ohlcv_50)


@pytest.fixture(scope="session")
def ohlcv_df_200(ohlcv_200: OHLCVArrays) -> pd.DataFrame:
    """Canonical pd.DataFrame with 200 bars and lowercase OHLCV column names.

    The primary DataFrame fixture for adapter extraction tests and
    indicator integration tests.
    """
    return _ohlcv_to_dataframe(ohlcv_200)

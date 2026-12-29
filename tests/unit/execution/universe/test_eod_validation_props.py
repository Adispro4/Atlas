# Feature: universe-live-execution-path
# Task 5.11: Property test for Property 11 — EOD bar validation
"""Hypothesis property test for ``_validate_bar()``.

P11: Valid DataFrames (all 5 OHLCV columns, no nulls, UTC-aware index,
positive finite OHLCV, non-negative volume) pass; frames with a single
defect fail.

``@settings(max_examples=200)``.

Requirements traced: Req 10.6.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.strategies import composite

from src.execution.universe.universe_scheduler import _validate_bar


# ── DataFrame Generators ─────────────────────────────────────────────────────


def _make_valid_df(
    open_val: float = 100.0,
    high_val: float = 105.0,
    low_val: float = 95.0,
    close_val: float = 102.0,
    volume_val: float = 1000.0,
) -> pd.DataFrame:
    """Build a valid single-row OHLCV DataFrame with UTC index."""
    idx = pd.DatetimeIndex([pd.Timestamp("2024-01-02", tz="UTC")], name="timestamp")
    return pd.DataFrame(
        {
            "open": [open_val],
            "high": [high_val],
            "low": [low_val],
            "close": [close_val],
            "volume": [volume_val],
        },
        index=idx,
    )


@composite
def valid_ohlcv_dataframes(draw: st.DrawFn) -> pd.DataFrame:
    """Generate a valid single-row OHLCV DataFrame with UTC-aware index."""
    open_val = draw(st.floats(min_value=0.01, max_value=10000.0, allow_nan=False, allow_infinity=False))
    close_val = draw(st.floats(min_value=0.01, max_value=10000.0, allow_nan=False, allow_infinity=False))
    high_val = draw(
        st.floats(min_value=max(open_val, close_val), max_value=10001.0, allow_nan=False, allow_infinity=False)
    )
    low_val = draw(st.floats(min_value=0.01, max_value=min(open_val, close_val), allow_nan=False, allow_infinity=False))
    volume_val = draw(st.floats(min_value=0.0, max_value=1e12, allow_nan=False, allow_infinity=False))

    idx = pd.DatetimeIndex([pd.Timestamp("2024-01-02", tz="UTC")], name="timestamp")
    return pd.DataFrame(
        {
            "open": [open_val],
            "high": [high_val],
            "low": [low_val],
            "close": [close_val],
            "volume": [volume_val],
        },
        index=idx,
    )


# Defect type strategies.
_DEFECT_TYPES = st.sampled_from(
    [
        "missing_column",
        "null_value",
        "no_tz",
        "wrong_tz",
        "negative_ohlc",
        "nan_ohlc",
        "inf_ohlc",
        "negative_volume",
        "nan_volume",
        "inf_volume",
    ]
)


def _inject_missing_column(draw: st.DrawFn, df: pd.DataFrame) -> pd.DataFrame:
    col = draw(st.sampled_from(["open", "high", "low", "close", "volume"]))
    return df.drop(columns=[col])


def _inject_null_value(draw: st.DrawFn, df: pd.DataFrame) -> pd.DataFrame:
    col = draw(st.sampled_from(["open", "high", "low", "close", "volume"]))
    df.loc[df.index[0], col] = np.nan
    return df


def _inject_no_tz(_draw: st.DrawFn, _df: pd.DataFrame) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp("2024-01-02")], name="timestamp")
    return pd.DataFrame(
        {"open": [100.0], "high": [105.0], "low": [95.0], "close": [102.0], "volume": [1000.0]},
        index=idx,
    )


def _inject_wrong_tz(_draw: st.DrawFn, _df: pd.DataFrame) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp("2024-01-02", tz="US/Eastern")], name="timestamp")
    return pd.DataFrame(
        {"open": [100.0], "high": [105.0], "low": [95.0], "close": [102.0], "volume": [1000.0]},
        index=idx,
    )


def _inject_bad_ohlc(draw: st.DrawFn, df: pd.DataFrame, value: float) -> pd.DataFrame:
    col = draw(st.sampled_from(["open", "high", "low", "close"]))
    df.loc[df.index[0], col] = value
    return df


def _inject_bad_volume(_draw: st.DrawFn, df: pd.DataFrame, value: float) -> pd.DataFrame:
    df.loc[df.index[0], "volume"] = value
    return df


@composite
def invalid_ohlcv_dataframes(draw: st.DrawFn) -> pd.DataFrame:
    """Generate a DataFrame with exactly one defect."""
    defect = draw(_DEFECT_TYPES)
    df = _make_valid_df()

    dispatch: dict[str, Any] = {
        "missing_column": lambda: _inject_missing_column(draw, df),
        "null_value": lambda: _inject_null_value(draw, df),
        "no_tz": lambda: _inject_no_tz(draw, df),
        "wrong_tz": lambda: _inject_wrong_tz(draw, df),
        "negative_ohlc": lambda: _inject_bad_ohlc(draw, df, -1.0),
        "nan_ohlc": lambda: _inject_bad_ohlc(draw, df, float("nan")),
        "inf_ohlc": lambda: _inject_bad_ohlc(draw, df, float("inf")),
        "negative_volume": lambda: _inject_bad_volume(draw, df, -1.0),
        "nan_volume": lambda: _inject_bad_volume(draw, df, float("nan")),
        "inf_volume": lambda: _inject_bad_volume(draw, df, float("inf")),
    }

    return dispatch[defect]()


# ── Property 11: Valid passes, invalid fails ─────────────────────────────────


@settings(max_examples=200)
@given(df=valid_ohlcv_dataframes())
def test_prop_11_valid_dataframes_pass(df: pd.DataFrame) -> None:
    """Valid DataFrames with all OHLCV, UTC tz, positive finite values pass."""
    assert _validate_bar(df, "TEST") is True


@settings(max_examples=200)
@given(df=invalid_ohlcv_dataframes())
def test_prop_11_invalid_dataframes_fail(df: pd.DataFrame) -> None:
    """DataFrames with a single defect fail validation."""
    assert _validate_bar(df, "TEST") is False

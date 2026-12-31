"""Tests for highest() and lowest() (stop entries, R20)."""

from __future__ import annotations

import math
from collections.abc import Callable

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from hypothesis.extra.numpy import arrays
from numpy.typing import NDArray

from src.indicators import highest, lowest


Indicator = Callable[[NDArray[np.float64], int], NDArray[np.float64]]

_BOTH: list[tuple[Indicator, Callable[[list[float]], float]]] = [(highest, max), (lowest, min)]
_PERIODS = st.integers(min_value=1, max_value=20)


def _series(*, allow_nan: bool) -> st.SearchStrategy[NDArray[np.float64]]:
    values = st.floats(min_value=-1e6, max_value=1e6, allow_nan=False)
    if allow_nan:
        values = st.one_of(values, st.just(math.nan))
    return arrays(dtype=np.float64, shape=st.integers(min_value=0, max_value=60), elements=values)


def _plain(data: NDArray[np.float64], period: int, pick: Callable[[list[float]], float]) -> list[float]:
    """The same rule written without NumPy."""
    result: list[float] = []
    for i in range(len(data)):
        window = [float(v) for v in data[max(0, i - period + 1) : i + 1]]
        if len(window) < period or any(math.isnan(v) for v in window):
            result.append(math.nan)
        else:
            result.append(pick(window))
    return result


@pytest.mark.parametrize(("func", "pick"), _BOTH)
@given(data=_series(allow_nan=True), period=_PERIODS)
def test_matches_plain_python(
    func: Indicator, pick: Callable[[list[float]], float], data: NDArray[np.float64], period: int
) -> None:
    original = data.copy()

    result = func(data, period)

    assert result.dtype == np.float64
    np.testing.assert_array_equal(result, np.array(_plain(data, period, pick), dtype=np.float64))
    np.testing.assert_array_equal(data, original)


@pytest.mark.parametrize(("func", "pick"), _BOTH)
@given(data=_series(allow_nan=True), period=_PERIODS, cut=st.integers(min_value=0, max_value=60))
def test_later_bars_change_nothing(
    func: Indicator, pick: Callable[[list[float]], float], data: NDArray[np.float64], period: int, cut: int
) -> None:
    np.testing.assert_array_equal(func(data[:cut], period), func(data, period)[:cut])


@pytest.mark.parametrize(("func", "expected"), [(highest, [5.0, 5.0, 4.0]), (lowest, [1.0, 2.0, 2.0])])
def test_warmup_is_period_minus_one_bars(func: Indicator, expected: list[float]) -> None:
    result = func(np.array([1.0, 5.0, 2.0, 4.0, 3.0]), 3)

    np.testing.assert_array_equal(result, np.array([np.nan, np.nan, *expected]))


@pytest.mark.parametrize("func", [highest, lowest])
def test_nan_lasts_as_long_as_it_is_in_the_window(func: Indicator) -> None:
    result = func(np.array([1.0, np.nan, 1.0, 1.0, 1.0]), 2)

    np.testing.assert_array_equal(np.isnan(result), [True, True, True, False, False])


@pytest.mark.parametrize("func", [highest, lowest])
def test_period_one_returns_an_independent_copy(func: Indicator) -> None:
    data = np.array([3.0, 1.0, 2.0])

    result = func(data, 1)

    np.testing.assert_array_equal(result, data)
    assert not np.shares_memory(result, data)


@pytest.mark.parametrize("func", [highest, lowest])
def test_constant_input(func: Indicator) -> None:
    result = func(np.full(6, 7.5), 4)

    np.testing.assert_array_equal(result, [np.nan, np.nan, np.nan, 7.5, 7.5, 7.5])


@pytest.mark.parametrize("func", [highest, lowest])
@pytest.mark.parametrize("length", [0, 1, 4])
def test_period_longer_than_the_data_is_all_nan(func: Indicator, length: int) -> None:
    result = func(np.ones(length), 5)

    assert result.shape == (length,)
    assert np.isnan(result).all()


@pytest.mark.parametrize("func", [highest, lowest])
def test_period_equal_to_the_data_gives_one_value(func: Indicator) -> None:
    result = func(np.ones(5), 5)

    np.testing.assert_array_equal(result, [np.nan, np.nan, np.nan, np.nan, 1.0])


@pytest.mark.parametrize("func", [highest, lowest])
@pytest.mark.parametrize(("period", "error"), [(0, ValueError), (-1, ValueError), (2.0, TypeError), (True, TypeError)])
def test_invalid_period_is_refused(func: Indicator, period: object, error: type[Exception]) -> None:
    with pytest.raises(error):
        func(np.ones(5), period)  # type: ignore[arg-type]

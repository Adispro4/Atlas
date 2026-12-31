"""highest and lowest as indicators of a portfolio simulator config (R20)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.backtest.portfolio_simulator import (
    INDICATOR_DISPATCH,
    IndicatorCondition,
    IndicatorRef,
    _build_cache_key,
    _compute_indicator_for_symbol,
)


@pytest.mark.parametrize(
    ("indicator", "column", "expected"),
    [
        ("highest", "high", [np.nan, 12.0, 14.0, 14.0]),
        ("lowest", "low", [np.nan, 8.0, 9.0, 7.0]),
        ("highest", "close", [np.nan, 11.0, 13.0, 13.0]),
    ],
)
def test_uses_the_named_price_column(indicator: str, column: str, expected: list[float]) -> None:
    df = pd.DataFrame(
        {
            "high": [11.0, 12.0, 14.0, 13.0],
            "low": [8.0, 9.0, 10.0, 7.0],
            "close": [10.0, 11.0, 13.0, 8.0],
        }
    )
    ref = IndicatorRef(indicator=indicator, column=column, params={"period": 2})

    result = _compute_indicator_for_symbol(ref, df, {}, INDICATOR_DISPATCH)

    np.testing.assert_array_equal(result, expected)


def test_columns_get_separate_cache_entries() -> None:
    of_high = IndicatorRef(indicator="highest", column="high", params={"period": 20})
    of_close = IndicatorRef(indicator="highest", params={"period": 20})

    assert _build_cache_key(of_high) != _build_cache_key(of_close)


def test_accepted_in_a_condition_without_output_selector() -> None:
    condition = IndicatorCondition(
        left=IndicatorRef(indicator="highest", column="high", params={"period": 20}),
        rule="cross_above",
        right=IndicatorRef(indicator="lowest", column="low", params={"period": 20}),
    )

    assert condition.left.indicator == "highest"

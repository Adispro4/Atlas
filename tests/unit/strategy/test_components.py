"""Every component against values worked out by hand or by pandas, and the rules that all of them keep."""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np
import pandas as pd
import pytest
from pydantic import TypeAdapter, ValidationError

from src.strategy.components import CONDITIONS, VALUES, Component, Condition, Market, Value


NAN = float("nan")
PRICE: dict[str, Any] = {"type": "price"}
_VALUE: TypeAdapter[Any] = TypeAdapter(Value)
_CONDITION: TypeAdapter[Any] = TypeAdapter(Condition)


def number(value: float) -> dict[str, Any]:
    return {"type": "number", "value": value}


def part(values: dict[str, Any]) -> Any:
    known = {item.model_fields["type"].default for item in VALUES}
    return (_VALUE if values["type"] in known else _CONDITION).validate_python(values)


def frame(
    closes: list[float], *, first: str = "2026-01-05", days: list[str] | None = None, **columns: Any
) -> pd.DataFrame:
    index = pd.DatetimeIndex(days, tz="UTC") if days else pd.bdate_range(first, periods=len(closes), tz="UTC")
    values = {"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1000.0} | columns
    return pd.DataFrame(values, index=index).astype("float64")


def walk(length: int, seed: int = 1) -> pd.DataFrame:
    """Random bars with every column different."""
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, length)))
    opened = close * (1 + rng.normal(0, 0.005, length))
    high = np.maximum(opened, close) * (1 + rng.uniform(0.001, 0.02, length))
    low = np.minimum(opened, close) * (1 - rng.uniform(0.001, 0.02, length))
    volume = rng.integers(1000, 9000, length)
    return frame(list(close), first="2023-01-02", open=opened, high=high, low=low, volume=volume)


def values_of(values: dict[str, Any], own: pd.DataFrame, **others: pd.DataFrame) -> list[float]:
    return list(Market(own, others).get(part(values)))


SMA2 = {"type": "sma", "days": 2}

BY_HAND: list[tuple[dict[str, Any], list[float]]] = [
    (PRICE, [10, 12, 11, 15, 9]),
    ({"type": "price", "of": "high"}, [11, 13, 12, 16, 10]),
    ({"type": "volume"}, [100, 200, 300, 400, 500]),
    (number(3), [3, 3, 3, 3, 3]),
    ({"type": "sma", "days": 3}, [NAN, NAN, 11, 38 / 3, 35 / 3]),
    ({"type": "highest", "days": 3}, [NAN, NAN, 12, 15, 15]),
    ({"type": "lowest", "days": 2, "source": {"type": "price", "of": "low"}}, [NAN, 9, 10, 10, 8]),
    ({"type": "ago", "days": 2}, [NAN, NAN, 10, 12, 11]),
    ({"type": "change", "days": 1}, [NAN, 20, -100 / 12, 400 / 11, -40]),
    ({"type": "obv"}, [100, 300, 0, 400, -100]),
    ({"type": "vwap", "days": 2}, [NAN, 34 / 3, 11.4, 93 / 7, 105 / 9]),
    ({"type": "stochastic", "days": 2}, [NAN, 75, 100 / 3, 5 / 6 * 100, 12.5]),
    ({"type": "stochastic", "days": 2, "smoothing": 2}, [NAN, NAN, 325 / 6, 175 / 3, 575 / 12]),
    ({"type": "bollinger", "days": 2, "line": "middle"}, [NAN, 11, 11.5, 13, 12]),
    ({"type": "bollinger", "days": 2, "line": "upper", "width": 1}, [NAN, 12, 12, 15, 15]),
    ({"type": "bollinger", "days": 2, "line": "lower"}, [NAN, 9, 10.5, 9, 6]),
    ({"type": "plus", "left": PRICE, "right": number(1)}, [11, 13, 12, 16, 10]),
    ({"type": "minus", "left": PRICE, "right": SMA2}, [NAN, 1, -0.5, 2, -3]),
    ({"type": "times", "left": number(2), "right": PRICE}, [20, 24, 22, 30, 18]),
    ({"type": "above", "left": PRICE, "right": number(11)}, [0, 1, 0, 1, 0]),
    ({"type": "above", "left": PRICE, "right": SMA2}, [NAN, 1, 0, 1, 0]),
    ({"type": "below", "left": PRICE, "right": number(11)}, [1, 0, 0, 0, 1]),
    ({"type": "between", "value": PRICE, "low": number(10), "high": number(12)}, [1, 1, 1, 0, 0]),
    ({"type": "crosses_above", "left": PRICE, "right": number(11)}, [NAN, 1, 0, 1, 0]),
    ({"type": "crosses_below", "left": PRICE, "right": number(11)}, [NAN, 0, 0, 0, 1]),
    ({"type": "rising", "value": PRICE, "days": 1}, [NAN, 1, 0, 1, 0]),
    ({"type": "falling", "value": PRICE, "days": 2}, [NAN, NAN, 0, 0, 0]),
    ({"type": "weekday", "weekdays": ["Monday", "Friday"]}, [1, 0, 0, 0, 1]),
    ({"type": "day_of_month", "first": 6, "last": 8}, [0, 1, 1, 1, 0]),
]  # fmt: skip


@pytest.mark.parametrize(
    ("values", "expected"), BY_HAND, ids=lambda item: item["type"] if isinstance(item, dict) else ""
)
def test_values_worked_out_by_hand(values: dict[str, Any], expected: list[float]) -> None:
    closes = [10.0, 12.0, 11.0, 15.0, 9.0]
    bars = frame(closes, high=[c + 1 for c in closes], low=[c - 1 for c in closes], volume=[100, 200, 300, 400, 500])

    assert values_of(values, bars) == pytest.approx(expected, nan_ok=True)


def _wilder(series: pd.Series, days: int) -> pd.Series:
    return series.ewm(alpha=1 / days, adjust=False).mean()


def _true_range(bars: pd.DataFrame) -> pd.Series:
    before = bars.close.shift()
    return pd.concat([bars.high - bars.low, (bars.high - before).abs(), (bars.low - before).abs()], axis=1).max(axis=1)


def _rsi(bars: pd.DataFrame, days: int) -> pd.Series:
    step = bars.close.diff().dropna()
    return 100 - 100 / (1 + _wilder(step.clip(lower=0), days) / _wilder(-step.clip(upper=0), days))


def _adx(bars: pd.DataFrame, days: int) -> pd.Series:
    up, down = bars.high.diff(), -bars.low.diff()
    plus, minus = up.where((up > down) & (up > 0), 0.0), down.where((down > up) & (down > 0), 0.0)
    a, b = _wilder(plus, days), _wilder(minus, days)
    return _wilder(((a - b).abs() / (a + b) * 100).fillna(0.0), days)


def _macd(bars: pd.DataFrame) -> pd.Series:
    fast, slow = (bars.close.ewm(span=days, adjust=False).mean() for days in (3, 6))
    return fast - slow


@pytest.mark.parametrize(
    ("values", "reference"),
    [
        ({"type": "ema", "days": 5}, lambda bars: bars.close.ewm(span=5, adjust=False).mean()),
        ({"type": "rsi", "days": 3}, lambda bars: _rsi(bars, 3)),
        ({"type": "atr", "days": 5}, lambda bars: _wilder(_true_range(bars), 5)),
        ({"type": "adx", "days": 5}, lambda bars: _adx(bars, 5)),
        ({"type": "macd", "fast": 3, "slow": 6, "signal": 4}, _macd),
        (
            {"type": "macd", "fast": 3, "slow": 6, "signal": 4, "line": "signal"},
            lambda bars: _macd(bars).ewm(span=4, adjust=False).mean(),
        ),
        (
            {"type": "macd", "fast": 3, "slow": 6, "signal": 4, "line": "histogram"},
            lambda bars: _macd(bars) - _macd(bars).ewm(span=4, adjust=False).mean(),
        ),
        ({"type": "sma", "days": 20}, lambda bars: bars.close.rolling(20).mean()),
        ({"type": "bollinger"}, lambda bars: bars.close.rolling(20).mean() - 2 * bars.close.rolling(20).std(ddof=0)),
    ],
    ids=lambda item: "-".join(str(value) for value in item.values()) if isinstance(item, dict) else "",
)
def test_averages_equal_those_of_pandas_once_they_have_settled(values: dict[str, Any], reference: Any) -> None:
    bars = walk(400)

    assert values_of(values, bars)[-200:] == pytest.approx(list(reference(bars))[-200:], rel=1e-6)


# One of each, nested so that every kind of part is inside another.
def every_component() -> list[dict[str, Any]]:
    plain: list[dict[str, Any]] = [
        PRICE, {"type": "volume"}, {"type": "sma", "days": 5}, {"type": "ema", "days": 5}, {"type": "rsi", "days": 3},
        {"type": "macd", "fast": 3, "slow": 6, "signal": 4}, {"type": "bollinger", "days": 7}, {"type": "atr", "days": 4},
        {"type": "adx", "days": 4}, {"type": "stochastic", "days": 6, "smoothing": 3}, {"type": "vwap", "days": 5},
        {"type": "highest", "days": 5}, {"type": "lowest", "days": 5}, {"type": "change", "days": 5},
        {"type": "ago", "days": 5}, {"type": "plus", "left": PRICE, "right": {"type": "atr", "days": 4}},
        {"type": "minus", "left": PRICE, "right": {"type": "ago", "days": 2}},
        {"type": "times", "left": PRICE, "right": number(1.1)},
        {"type": "ema", "days": 3, "source": {"type": "rsi", "days": 4}},
        {"type": "highest", "days": 4, "source": {"type": "ema", "days": 4}},
    ]  # fmt: skip
    above = {"type": "above", "left": PRICE, "right": {"type": "ema", "days": 5}}
    obv = {"type": "obv"}
    conditions: list[dict[str, Any]] = [
        above,
        {"type": "below", "left": PRICE, "right": {"type": "sma", "days": 9}},
        {"type": "between", "value": {"type": "rsi", "days": 3}, "low": number(20), "high": number(80)},
        {"type": "crosses_above", "left": PRICE, "right": {"type": "sma", "days": 4}},
        {"type": "crosses_below", "left": {"type": "rsi", "days": 3}, "right": number(50)},
        {"type": "rising", "value": {"type": "sma", "days": 4}, "days": 3},
        {"type": "falling", "value": PRICE, "days": 2},
        {"type": "weekday", "weekdays": ["Tuesday"]},
        {"type": "day_of_month", "first": 1, "last": 5},
        {"type": "all", "conditions": [above, {"type": "rising", "value": PRICE, "days": 1}]},
        {"type": "any", "conditions": [above, {"type": "falling", "value": PRICE, "days": 3}]},
        {"type": "not", "condition": above},
        {"type": "above", "left": obv, "right": {"type": "sma", "days": 5, "source": obv}},
    ]
    return plain + conditions


def _id(values: dict[str, Any]) -> str:
    return part(values).text()


def test_the_examples_cover_every_component() -> None:
    def types(item: Component) -> set[str]:
        return {type(item).__name__}.union(*(types(inner) for inner in item.parts()))

    seen = set().union(*(types(part(values)) for values in every_component()))
    assert seen == {item.__name__ for item in (*VALUES, *CONDITIONS)}


@pytest.mark.parametrize("values", every_component(), ids=_id)
def test_later_bars_never_change_an_earlier_value(values: dict[str, Any]) -> None:
    bars = walk(160)
    whole = values_of(values, bars)

    for length in (90, 120, 159):
        assert values_of(values, bars.iloc[:length]) == pytest.approx(whole[:length], nan_ok=True, rel=1e-12)


@pytest.mark.parametrize("values", every_component(), ids=_id)
def test_the_bars_that_it_asks_for_are_enough(values: dict[str, Any]) -> None:
    """With only those bars the last value is there, and the same as with a long history."""
    item, bars = part(values), walk(400, seed=5)
    needed = item.bars_needed()

    for end in range(300, 400, 7):
        short = Market(bars.iloc[end - needed : end]).last(item)
        assert short == pytest.approx(Market(bars.iloc[:end]).last(item), rel=2e-2, abs=2e-2)


@pytest.mark.parametrize("values", every_component(), ids=_id)
def test_bars_that_are_missing_or_strange_break_nothing(values: dict[str, Any]) -> None:
    item, bars = part(values), walk(60)
    flat = frame([10.0] * 60, volume=0.0)
    holed = bars.copy()
    holed.iloc[30] = NAN

    for some in (bars.iloc[:1], bars.iloc[:2], flat, holed):
        found = Market(some).get(item)
        assert len(found) == len(some)
        assert not np.isinf(found).any()


# ── Conditions with missing values (R63) ─────────────────────────────────────


def test_a_missing_value_is_never_true_also_inside_not() -> None:
    bars = frame([10.0, NAN, 12.0])
    above = {"type": "above", "left": PRICE, "right": number(11)}

    assert values_of(above, bars) == pytest.approx([0, NAN, 1], nan_ok=True)
    assert values_of({"type": "not", "condition": above}, bars) == pytest.approx([1, NAN, 0], nan_ok=True)


@pytest.mark.parametrize(
    ("kind", "expected"),
    # known false, known true and unknown, each beside true, false and unknown
    [("all", [0, 0, 0, 1, NAN, NAN]), ("any", [0, 1, NAN, 1, 1, NAN])],
)
def test_groups_decide_where_the_known_conditions_are_enough(kind: str, expected: list[float]) -> None:
    low, high = 1.0, 9.0
    bars = frame([low, low, low, high, high, NAN], open=[low, high, NAN, high, NAN, NAN])
    left = {"type": "above", "left": PRICE, "right": number(5)}
    right = {"type": "above", "left": {"type": "price", "of": "open"}, "right": number(5)}

    assert values_of({"type": kind, "conditions": [left, right]}, bars) == pytest.approx(expected, nan_ok=True)


# ── Another symbol (R83) ─────────────────────────────────────────────────────


def test_a_bar_of_another_symbol_counts_from_the_next_session_on() -> None:
    own = frame([1.0, 2.0, 3.0], days=["2026-01-05", "2026-01-06", "2026-01-08"])
    other = frame([10.0, 20.0, 30.0, 40.0], days=["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"])

    # The 7th was a holiday of the traded symbol, so what it decides after the 6th already knows the 7th.
    assert values_of({"type": "price", "symbol": "IDX"}, own, IDX=other) == [10, 30, 40]


def test_a_bar_of_another_symbol_is_used_for_five_days() -> None:
    own = frame([1.0] * 6, first="2026-01-05")
    other = frame([10.0], days=["2026-01-06"])

    found = values_of({"type": "price", "symbol": "IDX"}, own, IDX=other)
    assert found == pytest.approx([NAN, 10, 10, 10, 10, NAN], nan_ok=True)


def test_an_average_of_another_symbol_counts_its_own_days() -> None:
    own = frame([1.0, 2.0], days=["2026-01-08", "2026-01-09"])
    other = frame([10.0, 20.0, 30.0], days=["2026-01-07", "2026-01-08", "2026-01-09"])
    average = {"type": "sma", "days": 3, "source": {"type": "price", "symbol": "IDX"}}

    assert values_of(average, own, IDX=other) == pytest.approx([NAN, 20], nan_ok=True)


def test_two_symbols_are_compared_day_by_day() -> None:
    own = frame([1.0, 5.0])
    other = frame([2.0, 3.0])
    values = {"type": "above", "left": PRICE, "right": {"type": "price", "symbol": "IDX"}}

    assert values_of(values, own, IDX=other) == [0, 1]
    assert part(values).symbols() == {"", "IDX"}


def test_no_bar_of_the_other_symbol_gives_no_value() -> None:
    empty = frame([1.0]).iloc[:0]

    found = values_of({"type": "price", "symbol": "IDX"}, frame([1.0, 2.0]), IDX=empty)
    assert np.isnan(found).all()


# ── What is refused, and words ───────────────────────────────────────────────

RSI = {"type": "rsi", "days": 2}
HIGHEST = {"type": "highest", "days": 20}


@pytest.mark.parametrize(
    ("values", "text"),
    [
        ({"type": "above", "left": PRICE, "right": RSI}, "a price is compared with a percent"),
        ({"type": "above", "left": number(1), "right": number(2)}, "two fixed numbers"),
        ({"type": "above", "left": PRICE, "right": PRICE}, "compared with itself"),
        ({"type": "above", "left": RSI, "right": number(120)}, "always lies between 0 and 100"),
        ({"type": "above", "left": PRICE, "right": HIGHEST}, "never above the highest"),
        ({"type": "crosses_below", "left": PRICE, "right": {"type": "lowest", "days": 9}}, "never below the lowest"),
        ({"type": "above", "left": {"type": "obv"}, "right": number(5)}, "no fixed level"),
        ({"type": "times", "left": {"type": "obv"}, "right": number(5)}, "cannot be calculated with"),
        ({"type": "plus", "left": {"type": "obv"}, "right": {"type": "obv"}}, "cannot be calculated with"),
        ({"type": "plus", "left": PRICE, "right": RSI}, "cannot be added"),
        ({"type": "minus", "left": {"type": "atr"}, "right": PRICE}, "cannot be subtracted"),
        ({"type": "times", "left": PRICE, "right": PRICE}, "must be a number"),
        ({"type": "sma", "days": 3, "source": number(4)}, "is that number"),
        ({"type": "change", "days": 3, "source": RSI}, "only defined for a price"),
        ({"type": "macd", "fast": 9, "slow": 5}, "fewer than the slow"),
        ({"type": "between", "value": RSI, "low": number(9), "high": number(5)}, "below the upper"),
        ({"type": "rising", "value": number(9), "days": 5}, "neither rises nor falls"),
        ({"type": "weekday", "weekdays": ["Monday", "Monday"]}, "twice"),
        ({"type": "day_of_month", "first": 9, "last": 5}, "must not be after"),
        ({"type": "sma", "days": 0}, "greater than or equal to 1"),
        ({"type": "sma", "days": 3, "speed": 1}, "not permitted"),
        ({"type": "price", "symbol": "ko\n"}, "is not a symbol"),
    ],
)  # fmt: skip
def test_what_makes_no_sense_is_refused(values: dict[str, Any], text: str) -> None:
    with pytest.raises(ValidationError, match=text):
        part(values)


def test_a_breakout_uses_the_highest_of_the_day_before() -> None:
    breakout = {"type": "above", "left": PRICE, "right": {"type": "ago", "days": 1, "source": HIGHEST}}

    assert part(breakout).text() == "the close is above the highest of the close over 20 days 1 day ago"


def test_equal_components_are_equal_and_keep_their_form_as_json() -> None:
    for values in every_component():
        item = part(values)
        assert part(item.model_dump(mode="json")) == item
        assert hash(part(item.model_dump(mode="json"))) == hash(item)
        assert item.label


def test_the_day_of_a_bar_is_its_date() -> None:
    assert Market(frame([1.0])).days("")[0] == np.datetime64(date(2026, 1, 5))

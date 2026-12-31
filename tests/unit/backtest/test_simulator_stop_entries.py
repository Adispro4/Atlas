"""The ``STOP`` fill model and ``same_bar_exit`` of the portfolio simulator (stop-entries spec, R14 to R18, R29).

Unless a test says otherwise: daily bars, no slippage, no commission, 100,000
start capital and all-in sizing. A bar is ``(open, high, low, close)``. The
signal bar closes at 110, the level is that close (offset 0) and the limit is
10% beyond it: a buy stop 110 with limit 121, or a sell stop 110 with limit 99.
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.portfolio_simulator import (
    ExitLimitConfig,
    ExitStopConfig,
    IndicatorRef,
    SimulationConfig,
    StopPriceConfig,
)
from tests.unit.backtest.test_simulator_fill_rules import _FLAT, _SIGNAL, Bar, _frame, _only_trade, _run, _strategy


_QUIET: Bar = (100.0, 105.0, 99.0, 100.0)
"""Reaches neither the buy stop at 110 nor a signal."""


def _offset(pct: float = 0.0) -> StopPriceConfig:
    return StopPriceConfig(mode="offset_pct", offset_pct=pct)


def _highest(period: int) -> StopPriceConfig:
    ref = IndicatorRef(indicator="highest", column="high", params={"period": period})
    return StopPriceConfig(mode="indicator", indicator=ref)


def _stop_strategy(name: str = "s", **fields: Any) -> SimulationConfig:
    values: dict[str, Any] = {"fill_model": "STOP", "stop_price": _offset(), "stop_limit_pct": 10.0} | fields
    return _strategy(name, **values)


def _absolute_stop(price: float) -> ExitStopConfig:
    return ExitStopConfig(mode="absolute", price=price)


def _absolute_target(price: float) -> ExitLimitConfig:
    return ExitLimitConfig(mode="absolute", price=price)


def _outcome(strategy: SimulationConfig, bar: Bar) -> tuple[Any, ...] | None:
    """Entry price, exit price and exit type of the one trade on *bar*, which follows the signal, or ``None``."""
    result = _run(strategy, {"A": _frame([_FLAT, _SIGNAL, bar])})
    if result.num_trades == 0:
        return None
    trade = _only_trade(result)
    assert trade["entry_bar"] == trade["exit_bar"] == 2
    return trade["entry_price"], trade["exit_price"], trade["exit_type"]


# ── Where an entry fills (R14) ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("bar", "price"),
    [
        ((115.0, 118.0, 112.0, 116.0), 115.0),  # opens between the stop and the limit
        ((121.0, 125.0, 121.0, 124.0), 121.0),  # opens at the limit
        ((125.0, 126.0, 120.0, 124.0), 121.0),  # opens beyond the limit and comes back past it
        ((125.0, 126.0, 121.0, 124.0), None),  # only touches the limit
        ((125.0, 126.0, 122.0, 124.0), None),
        ((105.0, 112.0, 104.0, 108.0), 110.0),  # reaches the stop during the day
        ((105.0, 110.0, 104.0, 108.0), 110.0),
        ((105.0, 109.0, 104.0, 108.0), None),
    ],
)
def test_long_stop_entry_by_zone(bar: Bar, price: float | None) -> None:
    result = _run(_stop_strategy(), {"A": _frame([_FLAT, _SIGNAL, bar])})

    if price is None:
        assert result.num_trades == 0
        assert result.final_equity == 100_000.0
    else:
        trade = _only_trade(result)
        assert (trade["entry_bar"], trade["entry_price"], trade["fill_model"]) == (2, price, "STOP")
        assert trade["quantity"] == 826.0  # 100,000 / 121, the limit


@pytest.mark.parametrize(
    ("bar", "price"),
    [
        ((105.0, 108.0, 100.0, 102.0), 105.0),
        ((95.0, 100.0, 94.0, 96.0), 99.0),
        ((95.0, 99.0, 94.0, 96.0), None),
        ((115.0, 116.0, 108.0, 112.0), 110.0),
        ((115.0, 116.0, 111.0, 112.0), None),
    ],
)
def test_short_stop_entry_by_zone(bar: Bar, price: float | None) -> None:
    result = _run(_stop_strategy(direction="short"), {"A": _frame([_FLAT, _SIGNAL, bar])})

    if price is None:
        assert result.num_trades == 0
    else:
        trade = _only_trade(result)
        assert (trade["side"], trade["entry_price"]) == ("SHORT", price)
        assert trade["quantity"] == 1010.0  # 100,000 / 99, the limit


def test_slippage_never_passes_the_limit_and_is_costed() -> None:
    """100 bps: the trigger 110 pays 111.1, an open of 120.5 pays the limit, a return to 121 pays 121."""
    slipped = {"default_slippage_bps": 100}
    entries = {
        "trigger": (105.0, 112.0, 104.0, 112.0),
        "open": (120.5, 122.0, 115.0, 112.0),
        "return": (125.0, 126.0, 119.0, 112.0),
    }
    trades = {
        moment: _only_trade(_run(_stop_strategy(), {"A": _frame([_FLAT, _SIGNAL, bar])}, settings_=slipped))
        for moment, bar in entries.items()
    }

    assert {moment: trade["entry_price"] for moment, trade in trades.items()} == {
        "trigger": pytest.approx(111.1),
        "open": 121.0,
        "return": 121.0,
    }
    exit_price = 112.0 * 0.99
    for moment, entry_slipped in (("trigger", 1), ("open", 1), ("return", 0)):
        trade = trades[moment]
        expected = trade["quantity"] * (trade["entry_price"] * entry_slipped + exit_price) * 0.01
        assert trade["slippage_cost"] == pytest.approx(expected)


def test_float_noise_does_not_lift_the_level() -> None:
    """110 * 1.1 is 121.00000000000001 in floats: a high of 121 still reaches it, at 121."""
    result = _run(_stop_strategy(stop_price=_offset(10.0)), {"A": _frame([_FLAT, _SIGNAL, (112, 121, 111, 115)])})

    assert _only_trade(result)["entry_price"] == 121.0


# ── Where the level comes from (R15) ──────────────────────────────────────────


@pytest.mark.parametrize(("period", "level"), [(3, 130.0), (2, 111.0)])
def test_level_from_the_highest_high_on_the_signal_bar(period: int, level: float) -> None:
    bars = [(100.0, 130.0, 99.0, 100.0), _FLAT, _SIGNAL, (105.0, 131.0, 104.0, 125.0)]

    result = _run(_stop_strategy(stop_price=_highest(period)), {"A": _frame(bars)})

    assert _only_trade(result)["entry_price"] == level


@pytest.mark.parametrize(
    ("direction", "bar", "level"), [("long", (112, 118, 111, 115), 116.0), ("short", (108, 109, 100, 102), 104.0)]
)
def test_level_from_atr(direction: str, bar: Bar, level: float) -> None:
    """ATR(1) of the signal bar is 12: half of it beyond the close of 110."""
    strategy = _stop_strategy(direction=direction, atr_period=1, stop_price=StopPriceConfig(mode="atr", multiplier=0.5))

    result = _run(strategy, {"A": _frame([_FLAT, _SIGNAL, bar])})

    assert _only_trade(result)["entry_price"] == level


@pytest.mark.parametrize(
    "fields",
    [
        {"stop_price": _highest(10)},
        {"stop_price": StopPriceConfig(mode="atr", multiplier=1.0), "atr_period": 10},
        {"stop_price": _offset(100.0), "direction": "short"},
    ],
    ids=["indicator_nan", "no_atr", "level_of_zero"],
)
def test_no_order_without_a_level(fields: dict[str, Any]) -> None:
    result = _run(_stop_strategy(**fields), {"A": _frame([_FLAT, _SIGNAL, (110.0, 200.0, 1.0, 100.0)])})

    assert result.num_trades == 0


def test_a_level_already_passed_is_a_limit_order_below_the_market() -> None:
    """The lowest close of 2 bars is 100, the signal closes at 110: the next open of 108 is beyond 100 * 1.1."""
    ref = IndicatorRef(indicator="lowest", params={"period": 2})
    strategy = _stop_strategy(stop_price=StopPriceConfig(mode="indicator", indicator=ref))

    result = _run(strategy, {"A": _frame([_FLAT, _SIGNAL, (108.0, 112.0, 106.0, 109.0)])})

    assert _only_trade(result)["entry_price"] == 108.0


def test_plain_stop_buys_after_any_gap_and_says_so() -> None:
    """No limit: 909 shares sized at 110 are bought at the open of 150."""
    result = _run(_stop_strategy(stop_limit_pct=None), {"A": _frame([_FLAT, _SIGNAL, (150.0, 151.0, 149.0, 150.0)])})

    trade = _only_trade(result)
    assert (trade["entry_price"], trade["quantity"]) == (150.0, 909.0)
    assert len(result.assumptions) == 1
    assert "no price limit" in result.assumptions[0]


def test_assumptions_name_bar_direction_only_where_it_applies() -> None:
    data = {"A": _frame([_FLAT])}

    assert _run(_stop_strategy(), data).assumptions == []
    assert "bar_direction" in _run(_stop_strategy(same_bar_exit="bar_direction"), data).assumptions[0]
    assert _run(_strategy(same_bar_exit="bar_direction"), data).assumptions == []


# ── Waiting orders (R16) ──────────────────────────────────────────────────────


def test_order_expires_after_one_bar() -> None:
    bars = [_FLAT, _SIGNAL, _QUIET, (100.0, 130.0, 99.0, 100.0)]

    assert _run(_stop_strategy(), {"A": _frame(bars)}).num_trades == 0


def test_order_expires_on_a_day_without_a_bar() -> None:
    gap = _frame([_FLAT, _SIGNAL, (100.0, 130.0, 99.0, 100.0)], ["2024-01-01", "2024-01-02", "2024-01-04"])

    assert _run(_stop_strategy(), {"GAP": gap, "FULL": _frame([_FLAT] * 4)}).num_trades == 0


def test_waiting_order_reserves_its_cash() -> None:
    """A's order reserves 495 * 121 of 100,000, so B gets no order, although only B's price gets there."""
    data = {"A": _frame([_FLAT, _SIGNAL, _QUIET]), "B": _frame([_FLAT, _SIGNAL, (115.0, 118.0, 112.0, 116.0)])}

    result = _run(_stop_strategy(), data, max_position_pct=60.0)

    assert result.num_trades == 0
    assert result.equity_curve == [100_000.0] * 3


@pytest.mark.parametrize(
    ("bar_b", "bought"),
    [
        ((115.0, 118.0, 112.0, 116.0), "B"),  # at the open: before A, which triggers later
        ((105.0, 118.0, 104.0, 116.0), "A"),  # both trigger during the day: rank order
    ],
)
def test_capped_positions_go_to_opening_fills_then_to_rank(bar_b: Bar, bought: str) -> None:
    data = {"A": _frame([_FLAT, _SIGNAL, (105.0, 112.0, 104.0, 108.0)]), "B": _frame([_FLAT, _SIGNAL, bar_b])}

    result = _run(_stop_strategy(), data, max_positions=1, max_position_pct=40.0)

    assert _only_trade(result)["symbol"] == bought


# ── The entry bar (R17, R29) ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("bar", "worst_case", "bar_direction"),
    [
        # Rising: the low of 104 came before the trigger.
        ((100.0, 115.0, 104.0, 114.0), (110.0, 105.0, "stop"), (110.0, 114.0, "end_of_data")),
        # Falling: the low came after it.
        ((108.0, 112.0, 104.0, 106.0), (110.0, 105.0, "stop"), (110.0, 105.0, "stop")),
        # Rising, but closes at the stop-loss: the price was there after the entry.
        ((100.0, 112.0, 99.0, 105.0), (110.0, 105.0, "stop"), (110.0, 105.0, "stop")),
        # Filled at the open: everything came after.
        ((115.0, 118.0, 104.0, 117.0), (115.0, 105.0, "stop"), (115.0, 105.0, "stop")),
        # Stop-loss and target both within reach.
        ((100.0, 126.0, 104.0, 120.0), (110.0, 105.0, "stop"), (110.0, 125.0, "limit")),
        ((108.0, 126.0, 104.0, 106.0), (110.0, 105.0, "stop"), (110.0, 125.0, "limit")),
        ((100.0, 126.0, 99.0, 104.0), (110.0, 105.0, "stop"), (110.0, 125.0, "limit")),
        ((115.0, 126.0, 104.0, 120.0), (115.0, 105.0, "stop"), (115.0, 105.0, "stop")),
        # A target alone: the high after a trigger counts.
        ((100.0, 126.0, 108.0, 112.0), (110.0, 125.0, "limit"), (110.0, 125.0, "limit")),
        # After a return to the limit only the close is known to come after the entry.
        ((125.0, 126.0, 118.0, 122.0), (121.0, 122.0, "end_of_data"), (121.0, 122.0, "end_of_data")),
        ((124.0, 127.0, 118.0, 126.0), (121.0, 125.0, "limit"), (121.0, 125.0, "limit")),
        # After a return the low counts in both modes.
        ((125.0, 126.0, 104.0, 122.0), (121.0, 105.0, "stop"), (121.0, 105.0, "stop")),
    ],
)
def test_long_exit_on_the_entry_bar(bar: Bar, worst_case: tuple[Any, ...], bar_direction: tuple[Any, ...]) -> None:
    exits = {"exit_stop": _absolute_stop(105.0), "exit_limit": _absolute_target(125.0)}

    assert _outcome(_stop_strategy(**exits), bar) == worst_case
    assert _outcome(_stop_strategy(same_bar_exit="bar_direction", **exits), bar) == bar_direction


@pytest.mark.parametrize(
    ("bar", "worst_case", "bar_direction"),
    [
        # Falling: the high of 116 came before the trigger.
        ((118.0, 119.0, 108.0, 109.0), (110.0, 115.0, "stop"), (110.0, 109.0, "end_of_data")),
        # Rising: the high came after it.
        ((112.0, 116.0, 108.0, 113.0), (110.0, 115.0, "stop"), (110.0, 115.0, "stop")),
        # Falling, but closes at the stop-loss.
        ((120.0, 121.0, 108.0, 115.0), (110.0, 115.0, "stop"), (110.0, 115.0, "stop")),
        # Both within reach.
        ((118.0, 119.0, 94.0, 100.0), (110.0, 115.0, "stop"), (110.0, 95.0, "limit")),
        ((112.0, 119.0, 94.0, 113.0), (110.0, 115.0, "stop"), (110.0, 95.0, "limit")),
    ],
)
def test_short_exit_on_the_entry_bar(bar: Bar, worst_case: tuple[Any, ...], bar_direction: tuple[Any, ...]) -> None:
    exits = {"direction": "short", "exit_stop": _absolute_stop(115.0), "exit_limit": _absolute_target(95.0)}

    assert _outcome(_stop_strategy(**exits), bar) == worst_case
    assert _outcome(_stop_strategy(same_bar_exit="bar_direction", **exits), bar) == bar_direction


def test_bar_direction_changes_only_the_entry_bar() -> None:
    """On the next bar, which rises from 112 to 126 and also reaches 104, the stop-loss goes first."""
    strategy = _stop_strategy(
        same_bar_exit="bar_direction", exit_stop=_absolute_stop(105.0), exit_limit=_absolute_target(125.0)
    )
    bars = [_FLAT, _SIGNAL, (105.0, 112.0, 106.0, 108.0), (112.0, 126.0, 104.0, 120.0)]

    result = _run(strategy, {"A": _frame(bars)})

    trade = _only_trade(result)
    assert (trade["entry_bar"], trade["exit_bar"], trade["exit_price"], trade["exit_type"]) == (2, 3, 105.0, "stop")


# ── Stop-loss and target of the order (R5) ────────────────────────────────────


def test_distances_are_measured_from_the_level() -> None:
    """Level 110, stop-loss 10% below it: 99, although the entry at the open paid 115."""
    strategy = _stop_strategy(exit_stop=ExitStopConfig(mode="pct", pct=10.0))

    assert _outcome(strategy, (115.0, 118.0, 98.0, 100.0)) == (115.0, 99.0, "stop")


@pytest.mark.parametrize(
    "fields",
    [
        {"exit_stop": _absolute_stop(110.0)},
        {"exit_stop": _absolute_stop(115.0)},
        {"exit_limit": _absolute_target(121.0)},
        {"exit_limit": _absolute_target(100.0)},
        {"exit_stop": ExitStopConfig(mode="atr", multiplier=1.0), "atr_period": 10},
        {"exit_limit": ExitLimitConfig(mode="pct", pct=5.0)},
        {"direction": "short", "exit_stop": _absolute_stop(105.0)},
        {"direction": "short", "exit_limit": _absolute_target(99.0)},
    ],
)
def test_no_order_when_a_level_is_on_the_wrong_side(fields: dict[str, Any]) -> None:
    bar = (110.0, 118.0, 102.0, 110.0)

    assert _outcome(_stop_strategy(**fields), bar) is None
    assert _outcome(_stop_strategy(direction=fields.get("direction", "long")), bar) is not None


def test_without_a_limit_the_target_only_has_to_be_beyond_the_level() -> None:
    """Target 115 above the level of 110: an open of 120 buys and sells there."""
    strategy = _stop_strategy(stop_limit_pct=None, exit_limit=_absolute_target(115.0))

    assert _outcome(strategy, (120.0, 122.0, 118.0, 121.0)) == (120.0, 120.0, "limit")


# ── Configuration ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"stop_price": None}, "requires stop_price"),
        ({"stop_limit_pct": 0.0}, "greater than 0"),
        ({"same_bar_exit": "best_case"}, "worst_case"),
        ({"direction": "both"}, "direction='both'"),
        ({"stop_price": {"mode": "offset_pct"}}, "requires offset_pct"),
        ({"stop_price": {"mode": "atr"}}, "requires multiplier"),
        ({"stop_price": {"mode": "indicator"}}, "requires indicator"),
        ({"stop_price": {"mode": "offset_pct", "offset_pct": -1.0}}, "greater than or equal to 0"),
        ({"stop_price": {"mode": "atr", "multiplier": -1.0}}, "greater than or equal to 0"),
        ({"stop_price": {"mode": "indicator", "indicator": {"indicator": "nope"}}}, "Unrecognized indicator"),
        ({"stop_price": {"mode": "indicator", "indicator": {"indicator": "macd"}}}, "output_selector"),
    ],
)
def test_invalid_stop_config_is_refused(fields: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _stop_strategy(**fields)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"stop_limit_pct": None, "same_bar_exit": "bar_direction"},
        {"stop_price": _highest(20)},
        {"stop_price": StopPriceConfig(mode="atr", multiplier=0.0), "direction": "short"},
    ],
)
def test_stop_config_survives_json_and_plain_mappings(fields: dict[str, Any]) -> None:
    """The second form is how the CLI builds it from YAML."""
    config = _stop_strategy(**fields)

    assert SimulationConfig.model_validate_json(config.model_dump_json()) == config
    assert SimulationConfig(**config.model_dump()) == config


# ── No look-ahead ─────────────────────────────────────────────────────────────


@st.composite
def _bars(draw: st.DrawFn) -> list[Bar]:
    bars: list[Bar] = []
    for _ in range(draw(st.integers(min_value=4, max_value=20))):
        low, first, second, high = sorted(draw(st.lists(st.integers(90, 130), min_size=4, max_size=4)))
        opens, close = (first, second) if draw(st.booleans()) else (second, first)
        bars.append((float(opens), float(high), float(low), float(close)))
    return bars


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(bars=_bars(), cut=st.integers(min_value=2, max_value=19), mode=st.sampled_from(["worst_case", "bar_direction"]))
def test_later_bars_change_nothing_earlier(bars: list[Bar], cut: int, mode: str) -> None:
    """Up to the bar before the cut, a run on the first bars equals the run on all of them.

    The last bar of the shorter run is left out: it closes what is still held.
    """
    strategy = _stop_strategy(
        same_bar_exit=mode,
        stop_price=_highest(3),
        exit_stop=ExitStopConfig(mode="pct", pct=5.0),
        exit_limit=ExitLimitConfig(mode="pct", pct=15.0),
    )
    cut = min(cut, len(bars) - 1)

    full = _run(strategy, {"A": _frame(bars)})
    short = _run(strategy, {"A": _frame(bars[:cut])})

    assert short.equity_curve[: cut - 1] == full.equity_curve[: cut - 1]
    assert [t for t in short.trade_records_list if t["exit_bar"] < cut - 1] == [
        t for t in full.trade_records_list if t["exit_bar"] < cut - 1
    ]

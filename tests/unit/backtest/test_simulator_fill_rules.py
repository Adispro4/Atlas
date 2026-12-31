"""Fill, size and equity rules of the portfolio simulator (stop-entries spec, S5 to S18).

Unless a test says otherwise: daily bars, no slippage, no commission, 100,000
start capital and all-in sizing. A bar is ``(open, high, low, close)`` and the
entry rule is ``sma(1) > threshold``, so a signal is a close above the threshold.
"""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from src.backtest.portfolio_simulator import (
    SIMULATION_FILL_RULES,
    ExitLimitConfig,
    ExitStopConfig,
    IndicatorCondition,
    IndicatorRef,
    LimitPriceConfig,
    PortfolioSimulator,
    SimulationConfig,
    SimulationResult,
)
from src.backtest.sizing_rules import FixedFractionalRule
from src.core.config import BacktestConfig, TransactionCostConfig


if TYPE_CHECKING:
    from pathlib import Path


Bar = tuple[float, float, float, float]

_FLAT: Bar = (100.0, 101.0, 99.0, 100.0)
_SIGNAL: Bar = (100.0, 111.0, 99.0, 110.0)
"""Closes above 105: the signal of the default entry rule."""


def _frame(bars: list[Bar], days: list[str] | None = None) -> pd.DataFrame:
    index = (
        pd.DatetimeIndex(days, tz="UTC")
        if days is not None
        else pd.date_range("2024-01-01", periods=len(bars), freq="D", tz="UTC")
    )
    frame = pd.DataFrame(bars, columns=["open", "high", "low", "close"], index=index)
    frame["volume"] = 1000.0
    return frame


def _condition(rule: str, level: float) -> IndicatorCondition:
    return IndicatorCondition(left=IndicatorRef(indicator="sma", params={"period": 1}), right=level, rule=rule)


def _strategy(name: str = "s", above: float = 105.0, **fields: Any) -> SimulationConfig:
    return SimulationConfig(name=name, entry_setup=[_condition("threshold_above", above)], **fields)


def _run(
    strategies: SimulationConfig | list[SimulationConfig],
    data: dict[str, pd.DataFrame],
    *,
    costs: TransactionCostConfig | None = None,
    settings_: dict[str, Any] | None = None,
    **run_args: Any,
) -> SimulationResult:
    store = MagicMock()
    store.read.side_effect = lambda symbol, sec_type, bar_size: data.get(symbol)
    config = MagicMock()
    config.backtest = BacktestConfig(
        default_slippage_bps=0, transaction_costs={} if costs is None else {"equities": costs}
    ).model_copy(update=settings_ or {})
    result = PortfolioSimulator(store, config).run(strategies, list(data), "1 day", **run_args)
    assert result.status == "completed", result.error_message
    return result


def _only_trade(result: SimulationResult) -> dict[str, Any]:
    assert result.num_trades == 1, result.trade_records_list
    return result.trade_records_list[0]


def _fill(trade: dict[str, Any]) -> tuple[Any, ...]:
    return trade["entry_bar"], trade["entry_price"], trade["exit_bar"], trade["exit_price"], trade["exit_type"]


_STOP_95 = ExitStopConfig(mode="absolute", price=95.0)


# ── One test per fault ────────────────────────────────────────────────────────


def test_s5_reserved_cash_stays_in_the_equity() -> None:
    """A limit at 55 is placed on the second close and never reached: equity is 100,000 throughout."""
    strategy = _strategy(fill_model="LIMIT", limit_price=LimitPriceConfig(mode="offset_pct", offset_pct=50.0))

    result = _run(strategy, {"A": _frame([_FLAT, _SIGNAL, _FLAT])})

    assert result.num_trades == 0
    assert result.equity_curve == [100_000.0, 100_000.0, 100_000.0]
    assert result.final_equity == 100_000.0


def test_s6_stop_loss_fills_at_the_open_beyond_it() -> None:
    """Bought at 100, stop 95, next bar opens at 80: sold at 80, not at 95."""
    bars = [_FLAT, _SIGNAL, (100.0, 101.0, 99.0, 100.0), (80.0, 82.0, 78.0, 81.0), _FLAT]

    result = _run(_strategy(exit_stop=_STOP_95), {"A": _frame(bars)})

    assert _fill(_only_trade(result)) == (2, 100.0, 3, 80.0, "stop")


@pytest.mark.parametrize("entry_bar", [(100.0, 100.5, 99.5, 100.0), (100.0, 130.0, 92.0, 120.0)])
def test_s7_stop_distance_comes_from_the_signal_bar(entry_bar: Bar) -> None:
    """ATR(1) of the signal bar is 111 - 99 = 12, so the stop is 110 - 12 = 98 whatever the entry bar does.

    The bar after the entry falls to 97: stopped out at 98 in both cases.
    """
    strategy = _strategy(atr_period=1, exit_stop=ExitStopConfig(mode="atr", multiplier=1.0))
    later = (100.0, 101.0, 97.0, 99.0)
    bars = [_FLAT, _SIGNAL, entry_bar, later]

    result = _run(strategy, {"A": _frame(bars)}, max_position_pct=50.0)

    trade = result.trade_records_list[0]
    stopped_on = 2 if entry_bar[2] <= 98.0 else 3
    assert (trade["exit_bar"], trade["exit_price"], trade["exit_type"]) == (stopped_on, 98.0, "stop")


def test_s8_limit_entry_is_stopped_out_on_the_same_bar() -> None:
    """Buy limit 100 filled during bar 2, which falls to 90: stop 95 is hit on that bar."""
    strategy = _strategy(
        fill_model="LIMIT", limit_price=LimitPriceConfig(mode="fixed", price=100.0), exit_stop=_STOP_95
    )
    bars = [_FLAT, _SIGNAL, (102.0, 103.0, 90.0, 92.0), _FLAT]

    result = _run(strategy, {"A": _frame(bars)})

    trade = _only_trade(result)
    assert _fill(trade) == (2, 100.0, 2, 95.0, "stop")
    assert trade["duration_bars"] == 0


def test_s8_next_open_entry_is_stopped_out_on_the_same_bar() -> None:
    """Bought at the open of 100, the same bar falls to 90: sold at 95, and the run goes on."""
    bars = [_FLAT, _SIGNAL, (100.0, 101.0, 90.0, 92.0), _FLAT]

    result = _run(_strategy(exit_stop=_STOP_95), {"A": _frame(bars)})

    assert _fill(_only_trade(result)) == (2, 100.0, 2, 95.0, "stop")


def test_s9_buy_limit_fills_at_a_better_open() -> None:
    """Limit 95, the bar opens at 90 and never reaches 95: bought at 90."""
    strategy = _strategy(fill_model="LIMIT", limit_price=LimitPriceConfig(mode="fixed", price=95.0))
    bars = [_FLAT, _SIGNAL, (90.0, 94.0, 88.0, 92.0)]

    result = _run(strategy, {"A": _frame(bars)})

    assert _only_trade(result)["entry_price"] == 90.0


def test_s12_exit_rule_sells_at_the_next_open() -> None:
    """The rule (close above 140) is met at a close of 150, the next open is 110: sold at 110."""
    strategy = SimulationConfig(
        name="s",
        entry_setup=[_condition("threshold_above", 105.0), _condition("threshold_below", 120.0)],
        exit_rule=[_condition("threshold_above", 140.0)],
    )
    bars = [_FLAT, _SIGNAL, (100.0, 151.0, 99.0, 150.0), (110.0, 111.0, 100.0, 100.0)]

    result = _run(strategy, {"A": _frame(bars)})

    assert _fill(_only_trade(result)) == (2, 100.0, 3, 110.0, "rule")


def test_s12_same_close_sells_at_the_close_and_says_so() -> None:
    """Under SAME_CLOSE the entry and the rule exit trade at their closes, and the result names the assumption."""
    strategy = _strategy(fill_model="SAME_CLOSE", exit_rule=[_condition("threshold_above", 140.0)])
    bars = [_FLAT, _SIGNAL, (100.0, 151.0, 99.0, 150.0), _FLAT]

    result = _run(strategy, {"A": _frame(bars)})

    assert _fill(result.trade_records_list[0]) == (1, 110.0, 2, 150.0, "rule")
    assert len(result.assumptions) == 1
    assert "order at the close" in result.assumptions[0]
    assert _run(_strategy(), {"A": _frame(bars)}).assumptions == []


def test_s13_equity_holds_only_what_was_owned_that_day() -> None:
    """The order for the open of bar 2 (80) does not show on bar 1: equity is 100,000 there.

    909 shares (100,000 / 110) bought at 80 are worth 909 * 82 at the close of bar 2.
    """
    bars = [_FLAT, _SIGNAL, (80.0, 83.0, 79.0, 82.0)]

    result = _run(_strategy(), {"A": _frame(bars)})

    assert result.equity_curve == [100_000.0, 100_000.0, 100_000.0 + 909 * 2.0]


def test_s14_no_trade_without_a_bar_and_data_that_ends_closes_the_position() -> None:
    """GONE has bars 0 to 2 of five: bought at the open of bar 2, closed there at its close of 102 less 10%.

    Its flat prices after that give no signal, fill or exit. LIVE only supplies the five days.
    """
    gone = _frame([_FLAT, _SIGNAL, (100.0, 112.0, 99.0, 102.0)])
    live = _frame([_FLAT] * 5)

    result = _run(_strategy(above=101.0), {"GONE": gone, "LIVE": live}, settings_={"end_of_data_haircut_pct": 10.0})

    trade = _only_trade(result)
    assert _fill(trade) == (2, 100.0, 2, pytest.approx(91.8), "data_ended")
    assert result.equity_curve[2:] == [pytest.approx(100_000.0 - 909 * 8.2)] * 3


def test_s14_an_order_expires_on_a_day_without_a_bar() -> None:
    """GAP signals on day 2 and has no bar on day 3: nothing is bought on day 3."""
    gap = _frame([_FLAT, _SIGNAL, _FLAT], ["2024-01-01", "2024-01-02", "2024-01-04"])
    full = _frame([_FLAT] * 4)

    result = _run(_strategy(), {"GAP": gap, "FULL": full})

    assert result.num_trades == 0


def test_s15_each_strategy_has_its_own_equity_and_sharpe() -> None:
    """A winner and a loser: different curves and Sharpe, and the profits add up to the portfolio's."""
    up = _frame([_FLAT, _SIGNAL, (110.0, 121.0, 109.0, 120.0), (120.0, 131.0, 119.0, 130.0)])
    down_bars = [(50.0, 51.0, 49.0, 50.0), (50.0, 56.0, 49.0, 55.0), (55.0, 56.0, 49.0, 50.0), (50.0, 51.0, 44.0, 45.0)]
    winner = _strategy("winner", above=105.0)
    loser = SimulationConfig(
        name="loser",
        entry_setup=[_condition("threshold_above", 52.0), _condition("threshold_below", 60.0)],
    )

    result = _run([winner, loser], {"UP": up, "DOWN": _frame(down_bars)}, max_position_pct=40.0)

    curves = result.per_strategy_equity
    # winner: 40,000 / 110 = 363 shares, 110 to 130. loser: 40,000 / 55 = 727 shares, 55 to 45.
    assert curves["winner"][-1] == 50_000.0 + 363 * 20.0
    assert curves["loser"][-1] == 50_000.0 - 727 * 10.0
    np.testing.assert_allclose(np.add(curves["winner"], curves["loser"]), result.equity_curve)
    sharpe = {name: metrics["sharpe"] for name, metrics in result.per_strategy_metrics.items()}
    assert sharpe["winner"] > 0.0 > sharpe["loser"]


def test_s15_strategy_names_must_be_unique() -> None:
    with pytest.raises(Exception, match="unique"):
        _run([_strategy(), _strategy()], {"A": _frame([_FLAT])})


def test_s16_whole_shares_sized_at_the_signal_close() -> None:
    """100,000 / 110 (signal close) = 909.09: 909 shares, although the open is 100."""
    result = _run(_strategy(), {"A": _frame([_FLAT, _SIGNAL, _FLAT])})

    assert _only_trade(result)["quantity"] == 909.0


def test_s16_less_than_one_share_is_no_trade() -> None:
    result = _run(_strategy(), {"A": _frame([_FLAT, _SIGNAL, _FLAT])}, initial_capital=109.0)

    assert result.num_trades == 0


def test_s16_commission_takes_shares_not_the_trade() -> None:
    """909 shares at 110 cost 99,990 and a commission of 909 * 0.05 = 45.45 does not fit: 908 do."""
    costs = TransactionCostConfig(model="per_share", rate=0.05, minimum=0.0, maximum_pct=0.0)

    result = _run(_strategy(), {"A": _frame([_FLAT, _SIGNAL, _FLAT])}, costs=costs)

    assert _only_trade(result)["quantity"] == 908.0


def test_s16_volatility_and_atr_of_the_entry_bar_do_not_size() -> None:
    """ATR(1) on the signal bar is 12: 1% of 100,000 over a stop distance of 2 * 12 is 41 shares."""
    strategy = _strategy(
        atr_period=1,
        quantity=FixedFractionalRule(risk_pct=0.01),
        exit_stop=ExitStopConfig(mode="atr", multiplier=2.0),
    )
    bars = [_FLAT, _SIGNAL, (100.0, 180.0, 90.0, 100.0)]

    result = _run(strategy, {"A": _frame(bars)})

    assert _only_trade(result)["quantity"] == 41.0


def test_s17_limit_entry_needs_more_than_a_touch() -> None:
    """With 100 bps, a buy limit of 100 fills only when the low reaches 99."""
    strategy = _strategy(fill_model="LIMIT", limit_price=LimitPriceConfig(mode="fixed", price=100.0))

    touched = _run(
        strategy, {"A": _frame([_FLAT, _SIGNAL, (102.0, 103.0, 99.5, 101.0)])}, settings_={"default_slippage_bps": 100}
    )
    passed = _run(
        strategy, {"A": _frame([_FLAT, _SIGNAL, (102.0, 103.0, 99.0, 101.0)])}, settings_={"default_slippage_bps": 100}
    )

    assert touched.num_trades == 0
    assert _only_trade(passed)["entry_price"] == 100.0


def test_s17_target_fills_at_a_better_open() -> None:
    """Target 105, the next bar opens at 120: sold at 120, even though the bar later falls through the stop."""
    strategy = _strategy(exit_stop=_STOP_95, exit_limit=ExitLimitConfig(mode="absolute", price=115.0))
    bars = [_FLAT, _SIGNAL, _FLAT, (120.0, 121.0, 90.0, 92.0)]

    result = _run(strategy, {"A": _frame(bars)})

    assert _fill(_only_trade(result)) == (2, 100.0, 3, 120.0, "limit")


def test_s17_target_after_an_entry_during_the_day_needs_the_close() -> None:
    """A high of 130 may have come before the limit entry at 100: the target of 115 is not counted."""
    strategy = _strategy(
        fill_model="LIMIT",
        limit_price=LimitPriceConfig(mode="fixed", price=100.0),
        exit_limit=ExitLimitConfig(mode="absolute", price=85.0),
    )
    bars = [_FLAT, _SIGNAL, (105.0, 130.0, 99.0, 112.0), _FLAT]

    result = _run(strategy, {"A": _frame(bars)})

    # absolute mode mirrors 85 around the limit of 100: target 115
    assert _fill(_only_trade(result)) == (2, 100.0, 3, 100.0, "end_of_data")


def test_s18_short_positions_pay_borrowing_by_calendar_days() -> None:
    """909 shares sold short at 100 and held over a weekend at 10% a year.

    Friday to Monday: 909 * 100 * 0.10 * 3 / 365 = 74.71; Monday to Tuesday: a third of that.
    """
    bars = [_FLAT, _SIGNAL, _FLAT, _FLAT, _FLAT]
    days = ["2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08", "2024-01-09"]

    result = _run(_strategy(direction="short"), {"A": _frame(bars, days)}, settings_={"short_borrow_pct": 10.0})

    trade = result.trade_records_list[0]
    borrow = 909 * 100.0 * 0.10 * (3 + 1) / 365
    assert trade["pnl"] == pytest.approx(-borrow)
    assert result.final_equity == pytest.approx(100_000.0 - borrow)


def test_s18_final_equity_includes_the_cost_of_closing() -> None:
    """1 USD a share: 900 shares cost 900 to buy and 900 to sell, and both are in the last equity."""
    costs = TransactionCostConfig(model="per_share", rate=1.0, minimum=0.0, maximum_pct=0.0)

    result = _run(_strategy(), {"A": _frame([_FLAT, _SIGNAL, _FLAT])}, costs=costs, max_position_pct=90.0)

    assert result.final_equity == 100_000.0 - 2 * 818
    assert result.equity_curve[-1] == result.final_equity


def test_the_saved_run_records_the_fill_rules(tmp_path: Path) -> None:
    store = MagicMock()
    store.read.return_value = _frame([_FLAT, _SIGNAL, _FLAT])
    config = MagicMock()
    config.backtest = BacktestConfig()
    database = tmp_path / "registry.sqlite"

    result = PortfolioSimulator(store, config, database).run(_strategy(), ["A"], "1 day")

    with sqlite3.connect(database) as connection:
        (metrics,) = connection.execute("SELECT metrics_json FROM simulation_runs").fetchone()
    assert result.fill_rules == json.loads(metrics)["fill_rules"] == SIMULATION_FILL_RULES == 2


# ── Properties ────────────────────────────────────────────────────────────────


_BPS = 10


@st.composite
def _market(draw: st.DrawFn) -> dict[str, pd.DataFrame]:
    """Two symbols over the same days, with gaps in the price and missing days, calm or wild."""
    days = draw(st.integers(min_value=3, max_value=14))
    low_move, high_move = draw(st.sampled_from([(0.97, 1.03), (0.8, 1.25)]))
    move = st.floats(min_value=low_move, max_value=high_move)
    data = {}
    for symbol in ("A", "B"):
        close = 100.0
        bars = []
        for _ in range(days):
            opening = round(close * draw(move), 2)
            close = round(opening * draw(move), 2)
            high = round(max(opening, close) * draw(st.floats(min_value=1.0, max_value=1.1)), 2)
            low = round(min(opening, close) * draw(st.floats(min_value=0.9, max_value=1.0)), 2)
            bars.append((opening, high, low, close))
        frame = _frame(bars)
        keep = [True, *(draw(st.sampled_from([True, True, True, False])) for _ in range(days - 1))]
        data[symbol] = frame[keep]
    return data


def _mixed_strategies() -> list[SimulationConfig]:
    exits = {
        "exit_stop": ExitStopConfig(mode="pct", pct=6.0),
        "exit_limit": ExitLimitConfig(mode="pct", pct=9.0),
    }
    return [
        _strategy("market", above=101.0, exit_rule=[_condition("threshold_below", 100.0)], **exits),
        _strategy(
            "limit",
            above=99.0,
            fill_model="LIMIT",
            limit_price=LimitPriceConfig(mode="offset_pct", offset_pct=2.0),
            direction="both",
            **exits,
        ),
        _strategy("close", above=100.0, fill_model="SAME_CLOSE", **exits),
    ]


def _simulate(data: dict[str, pd.DataFrame]) -> SimulationResult:
    costs = TransactionCostConfig(model="per_share", rate=0.01, minimum=1.0, maximum_pct=0.0)
    return _run(
        _mixed_strategies(),
        data,
        costs=costs,
        settings_={"default_slippage_bps": _BPS, "short_borrow_pct": 5.0},
        max_position_pct=20.0,
    )


_PROPERTY = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@_PROPERTY
@given(_market())
def test_cash_plus_positions_equals_equity_each_day(data: dict[str, pd.DataFrame]) -> None:
    """The equity of each day, rebuilt from the trades and the prices alone."""
    result = _simulate(data)
    index = data["A"].index.union(data["B"].index)
    closes = {symbol: frame["close"].reindex(index).ffill() for symbol, frame in data.items()}

    for day in range(result.num_bars):
        equity = 100_000.0
        for trade in result.trade_records_list:
            if trade["exit_bar"] <= day:
                equity += trade["pnl"]
                continue
            if trade["entry_bar"] > day:
                continue
            close = closes[trade["symbol"]]
            equity -= max(trade["quantity"] * 0.01, 1.0)  # commission of the entry
            move = close.iloc[day] - trade["entry_price"]
            if trade["side"] == "SHORT":
                move = -move
                for k in range(trade["entry_bar"] + 1, day + 1):
                    nights = (index[k] - index[k - 1]).days
                    equity -= trade["quantity"] * close.iloc[k - 1] * 0.05 * nights / 365
            equity += trade["quantity"] * move
        assert result.equity_curve[day] == pytest.approx(equity, rel=1e-9)


@_PROPERTY
@given(_market())
def test_no_fill_outside_the_bar_except_slippage(data: dict[str, pd.DataFrame]) -> None:
    result = _simulate(data)
    index = data["A"].index.union(data["B"].index)
    slip = _BPS / 10_000

    for trade in result.trade_records_list:
        for bar, price in ((trade["entry_bar"], trade["entry_price"]), (trade["exit_bar"], trade["exit_price"])):
            day = index[bar]
            assert day in data[trade["symbol"]].index, "traded on a day without a bar"
            prices = data[trade["symbol"]].loc[day]
            assert prices["low"] * (1 - slip) - 1e-4 <= price <= prices["high"] * (1 + slip) + 1e-4


@_PROPERTY
@given(_market(), st.data())
def test_later_bars_change_nothing_before_them(data: dict[str, pd.DataFrame], choice: st.DataObject) -> None:
    """Changing all bars from a day on leaves the equity and the trades before it as they were.

    A symbol keeps the days on which it has bars: that a symbol's data ends is
    what closes its position on its last bar.
    """
    index = data["A"].index.union(data["B"].index)
    assume(len(index) > 1)
    cut = choice.draw(st.integers(min_value=1, max_value=len(index) - 1))
    changed = {}
    for symbol, frame in data.items():
        factor = np.where(frame.index >= index[cut], 1.3, 1.0)
        changed[symbol] = frame.mul(factor, axis=0)

    before, after = _simulate(data), _simulate(changed)

    assert after.equity_curve[:cut] == before.equity_curve[:cut]
    closed_before = [t for t in before.trade_records_list if t["exit_bar"] < cut]
    assert [t for t in after.trade_records_list if t["exit_bar"] < cut] == closed_before

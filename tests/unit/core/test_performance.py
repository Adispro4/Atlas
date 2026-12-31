"""The arithmetic of the trading pages, against figures worked out by hand (R48, R49)."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date
from decimal import Decimal

import numpy as np
import pytest

from src.backtest.metrics import sharpe_ratio
from src.core.performance import (
    Fill,
    closings,
    daily_profits,
    daily_returns,
    falls_of,
    paid_for_positions,
    running_sharpe,
    strung_curve,
    weekdays_without_row,
)


def _money(*values: str) -> list[Decimal]:
    return [Decimal(value) for value in values]


def test_the_first_row_counts_from_zero() -> None:
    assert daily_profits(_money("10", "25", "20")) == _money("10", "15", "-5")
    assert daily_profits([]) == []


def test_returns_of_the_account_are_against_the_equity_of_the_row_before() -> None:
    profits = _money("10", "15", "-5")

    found = daily_returns(profits, _money("1010", "1025", "1020"), Decimal(1000))

    assert found == pytest.approx([10 / 1000, 15 / 1010, -5 / 1025])


def test_a_strategy_without_allocated_keeps_the_last_one() -> None:
    found = daily_returns(_money("10", "15", "-5"), [Decimal(1000), None, None], Decimal(1000))

    assert found == pytest.approx([0.01, 0.015, -0.005])


def test_a_strategy_that_never_had_a_capital_has_no_returns() -> None:
    found = daily_returns(_money("10", "15"), [None, None], None)

    assert found == [None, None]
    assert strung_curve(found) == [None, None]
    assert falls_of(strung_curve(found)) == [None, None]


def test_returns_begin_after_the_first_capital() -> None:
    found = daily_returns(_money("1", "2", "5"), [None, Decimal(500), Decimal(500)], None)

    assert found[:2] == [None, None]
    assert found[2] == pytest.approx(0.01)


def test_no_return_on_a_capital_of_nothing() -> None:
    assert daily_returns(_money("5"), _money("0"), Decimal(0)) == [None]


def test_the_curve_strings_the_returns_together() -> None:
    assert strung_curve([None, 0.1, -0.1]) == [None, pytest.approx(1.1), pytest.approx(0.99)]


def test_the_fall_is_measured_from_the_highest_value_with_the_start_included() -> None:
    assert falls_of([1.1, 0.99]) == [0.0, pytest.approx(-0.1)]
    assert falls_of([0.9, 0.95]) == [pytest.approx(-0.1), pytest.approx(-0.05)]


def test_sharpe_by_hand() -> None:
    returns = [0.01, 0.03] * 10

    # mean 0.02, standard deviation with n - 1: sqrt(20 * 0.01 ** 2 / 19)
    expected = 0.02 / math.sqrt(20 * 0.0001 / 19) * math.sqrt(252)

    assert running_sharpe(returns) == pytest.approx(expected)


def test_sharpe_is_that_of_the_backtest() -> None:
    returns = [0.012, -0.004, 0.003, -0.011, 0.007] * 6
    curve = np.cumprod(np.concatenate([[1.0], 1 + np.array(returns)]))

    assert running_sharpe(returns) == pytest.approx(sharpe_ratio(curve, None))


def test_fewer_than_twenty_returns_are_not_enough() -> None:
    assert running_sharpe([0.01, 0.02] * 9 + [0.01]) is None
    assert running_sharpe([0.01, 0.02] * 10) is not None
    assert running_sharpe([None] * 30 + [0.01, 0.02] * 9) is None


def test_a_flat_curve_has_no_sharpe() -> None:
    assert running_sharpe([0.0] * 30) is None
    # Equal returns that differ in the last bit must not give a huge ratio.
    assert running_sharpe([0.1 + 0.2, 0.3] * 15) is None


def test_the_window_takes_the_last_returns() -> None:
    returns = [-0.5, 0.5] * 20 + [0.01, 0.03] * 30

    assert running_sharpe(returns, 60) == pytest.approx(running_sharpe([0.01, 0.03] * 30))
    assert running_sharpe(returns, 60) != pytest.approx(running_sharpe(returns))


def test_weekdays_without_a_row() -> None:
    friday, tuesday = date(2026, 3, 20), date(2026, 3, 24)

    assert weekdays_without_row([friday, tuesday]) == 1  # Monday, the weekend does not count
    assert weekdays_without_row([friday]) == 0
    assert weekdays_without_row([]) == 0


# ── Closings ─────────────────────────────────────────────────────────────


def _fill(  # noqa: PLR0913 - one argument for each column
    day: int,
    bought: bool,
    quantity: str,
    price: str,
    *,
    pnl: str | None = "0",
    fee: str | None = "1",
    order: int = 0,
    symbol: str = "KO",
    reason: str | None = None,
) -> Fill:
    return Fill(
        symbol=symbol,
        day=date(2026, 3, day),
        bought=bought,
        quantity=Decimal(quantity),
        price=Decimal(price),
        order=order or day,
        commission=None if fee is None else Decimal(fee),
        price_pnl=None if pnl is None else Decimal(pnl),
        currency_pnl=None if pnl is None else Decimal(0),
        reason=reason,
        currency="USD",
    )


def test_each_part_exit_is_a_line_with_its_share_of_the_commission() -> None:
    fills = [
        _fill(2, True, "10", "100", fee="2"),
        _fill(3, False, "4", "110", pnl="40", reason="take_profit"),
        _fill(4, False, "6", "90", pnl="-60", reason="stop_loss"),
    ]

    first, second = closings(fills)

    # 40 - 1 of the sale - 4/10 of the 2 of the purchase
    assert (first.quantity, first.entry_price, first.result, first.reason) == (4, 100, Decimal("38.2"), "take_profit")
    assert (second.quantity, second.result) == (6, Decimal("-62.2"))
    assert first.long
    assert first.opened == date(2026, 3, 2)


def test_shares_bought_first_are_sold_first() -> None:
    fills = [_fill(2, True, "5", "100"), _fill(3, True, "5", "120"), _fill(4, False, "8", "130", pnl="1")]

    [line] = closings(fills)

    assert line.entry_price == Decimal("107.5")
    assert line.quantity == 8
    # 1 - 1 - 1 (first purchase) - 3/5 of the second
    assert line.result == Decimal("-1.6")


def test_a_reversal_is_split_into_a_closing_and_an_opening() -> None:
    fills = [
        _fill(2, True, "10", "100"),
        _fill(3, False, "15", "110", pnl="100", fee="3", reason="reversal"),
        _fill(4, True, "5", "105", pnl="25"),
    ]

    long, short = closings(fills)

    assert (long.long, long.quantity, long.result) == (True, 10, Decimal(100) - 2 - 1)
    assert (short.long, short.quantity, short.entry_price) == (False, 5, 110)
    assert short.result == Decimal(25) - 1 - 1


def test_fills_of_one_order_are_one_line() -> None:
    fills = [
        _fill(2, True, "10", "100", fee="2"),
        _fill(3, False, "5", "110", pnl="50", order=77),
        _fill(3, False, "5", "112", pnl="60", order=77),
    ]

    [line] = closings(fills)

    assert (line.quantity, line.exit_price, line.result) == (10, 111, Decimal(106))


def test_a_result_that_is_not_stored_is_not_invented() -> None:
    assert closings([_fill(2, True, "1", "1"), _fill(3, False, "1", "2", pnl=None)])[0].result is None
    assert closings([_fill(2, True, "1", "1", fee=None), _fill(3, False, "1", "2")])[0].result is None


def test_symbols_are_matched_apart_and_an_open_position_is_no_line() -> None:
    fills = [_fill(2, True, "1", "1"), _fill(3, False, "1", "2", symbol="PEP")]

    assert closings(fills) == []


# ── What the open positions had cost, by day ─────────────────────────────


def _days(*numbers: int) -> list[date]:
    return [_fill(number, True, "1", "1").day for number in numbers]


def test_partial_closes_leave_the_cost_of_the_newest_shares() -> None:
    fills = [
        _fill(2, True, "10", "100"),
        _fill(3, True, "10", "120"),
        _fill(5, False, "15", "200"),  # the 10 at 100 and 5 of those at 120
        _fill(6, False, "5", "90"),
    ]

    found = paid_for_positions([fills], _days(1, 2, 3, 4, 5, 6))

    assert [day.get("USD") for day in found] == [None, 1000, 2200, 2200, 600, None]


def test_a_short_position_counts_with_its_absolute_cost() -> None:
    fills = [_fill(2, False, "10", "50"), _fill(3, True, "4", "40"), _fill(4, True, "10", "45")]

    found = paid_for_positions([fills], _days(2, 3, 4))

    # The last buy closes the 6 left and opens 4 bought ones at 45.
    assert [day.get("USD") for day in found] == [500, 300, 180]


def test_each_strategy_closes_only_its_own_shares() -> None:
    bought = [_fill(2, True, "10", "100")]
    short = [_fill(3, False, "10", "110")]

    found = paid_for_positions([bought, short], _days(3))

    assert found == [{"USD": Decimal(2100)}]


def test_each_currency_stands_alone_and_a_fill_before_the_first_day_counts() -> None:
    pounds = replace(_fill(1, True, "100", "80", symbol="VUAG"), currency="GBP")

    found = paid_for_positions([[pounds, _fill(3, True, "1", "10")]], _days(2, 4))

    assert found == [{"GBP": Decimal(8000)}, {"GBP": Decimal(8000), "USD": Decimal(10)}]


def test_no_trades_and_no_days() -> None:
    assert paid_for_positions([], _days(1)) == [{}]
    assert paid_for_positions([[_fill(1, True, "1", "1")]], []) == []

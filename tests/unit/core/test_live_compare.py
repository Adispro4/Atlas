"""Every row of the table in the design of the comparison with the backtest (R50), with hand-made rows."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from src.core.live_compare import (
    Comparison,
    FillRow,
    Finding,
    OrderRow,
    Records,
    SignalRow,
    TradeResult,
    compare,
)


D1, D2, D3, D4, D5 = (date(2026, 3, day) for day in (2, 3, 4, 5, 6))
SLIPPAGE = Decimal("0.0002")


def signal(day: date, wanted: int | None, outcome: str = "submitted", reason: str | None = None) -> SignalRow:
    return SignalRow(day, "KO", None if wanted is None else Decimal(wanted), outcome, reason)


def order(day: date, quantity: int = 10, action: str = "BUY") -> OrderRow:
    return OrderRow(day, "KO", action, Decimal(quantity))


def fill(day: date, side: str = "BUY", quantity: int = 10, price: str = "100", reason: str | None = None) -> FillRow:
    return FillRow(day, "KO", side, Decimal(quantity), Decimal(price), reason)


def run(live: Records, backtest: Records, **values: Any) -> Comparison:
    given = {"first_day": D1, "last_day": D5, "held": {}, "slippage": SLIPPAGE}
    return compare(live, backtest, **(given | values))


def entry(day: date = D1, quantity: int = 10, price: str = "100") -> Records:
    return Records([signal(day, quantity)], [order(day, quantity)], [fill(day, quantity=quantity, price=price)])


def joined(*parts: Records) -> Records:
    return Records(
        [row for part in parts for row in part.signals],
        [row for part in parts for row in part.orders],
        [row for part in parts for row in part.fills],
    )


def leave(day: date, reason: str = "signal", price: str = "110") -> Records:
    return Records([signal(day, 0)], [order(day, action="SELL")], [fill(day, "SELL", price=price, reason=reason)])


def only(found: Comparison) -> Finding:
    assert len(found.findings) == 1, [item.title for item in found.findings]
    return found.findings[0]


def test_all_equal_gives_no_finding_and_one_matching_trade() -> None:
    both = joined(entry(), leave(D3))

    found = run(both, both)

    assert found.findings == ()
    assert (found.compared, found.same) == (2, 2)
    assert [(trade.first, trade.last, trade.result) for trade in found.trades] == [(D1, D3, TradeResult.MATCHED)]
    assert [rebalance.result for rebalance in found.rebalances] == [TradeResult.MATCHED] * 2


def test_an_open_trade_is_not_complete() -> None:
    assert run(entry(), entry()).trades == ()


def test_days_outside_the_period_do_not_count() -> None:
    assert run(entry(D1), Records(), first_day=D2).compared == 0


def test_another_wanted_position() -> None:
    live = Records([signal(D1, 12)], [order(D1, 12)], [fill(D1, quantity=12)])

    found = only(run(live, entry()))

    assert (found.title, found.explained) == ("another signal", False)
    assert found.text == "Atlas wanted to hold 12 shares. The backtest wanted to hold 10 shares."


def test_of_several_rows_of_a_day_the_last_one_counts() -> None:
    live = Records([signal(D1, 3), signal(D1, 10)], [order(D1)], [fill(D1)])

    assert run(live, entry()).findings == ()


@pytest.mark.parametrize(
    ("live", "noted", "cause"),
    [
        ([signal(D1, None, "missed", "The PC was off")], None, "The PC was off"),
        ([SignalRow(D1, None, None, "failed", "the data failed")], None, "the data failed"),
        ([], "not run live: Atlas was off", "Atlas was off"),
        ([], None, "Atlas has no record of a run"),
    ],
)
def test_a_morning_without_a_run_is_explained(live: list[SignalRow], noted: str | None, cause: str) -> None:
    backtest = Records([signal(D1, 10, reason=noted)], [order(D1)], [fill(D1)])

    found = only_first(run(Records(live), backtest))

    assert (found.title, found.explained, found.cause) == ("not run by Atlas", True, cause)


def only_first(found: Comparison) -> Finding:
    assert found.differences == []
    return found.findings[0]


@pytest.mark.parametrize(
    "reason",
    [
        "concentration_limit",
        "currency_exposure_limit",
        "other_fund_of_the_group, already used by other",
        "daily_halt_active",
        "kill_switch_active",
    ],
)
def test_a_refusal_by_a_shared_limit_is_explained(reason: str) -> None:
    found = run(Records([signal(D1, 10, "rejected", reason)]), entry())

    assert [(item.title, item.explained) for item in found.findings] == [("refused only by Atlas", True)]


def test_another_refusal_is_a_difference() -> None:
    found = only(run(Records([signal(D1, 10, "rejected", "price_cap")]), entry()))

    assert (found.title, found.explained, found.cause) == ("refused only by Atlas", False, "price_cap")


def test_a_refusal_of_the_backtest_alone_is_a_difference() -> None:
    found = only(run(entry(), Records([signal(D1, 10, "rejected", "capital")])))

    assert (found.title, found.explained) == ("refused only by the backtest", False)


def test_refused_by_both_is_the_same() -> None:
    both = Records([signal(D1, 10, "rejected", "capital")])

    assert run(both, both).findings == ()


def test_another_order_size_hides_the_fill_that_follows_from_it() -> None:
    live = Records([signal(D1, 10)], [order(D1, 9)], [fill(D1, quantity=9)])

    found = only(run(live, entry()))

    assert found.title == "another size"
    assert found.text == "Atlas sent an order to buy 9. The backtest sent an order to buy 10."


def test_several_fills_of_one_order_are_one_fill_at_their_average() -> None:
    live = Records([signal(D1, 10)], [order(D1)], [fill(D1, quantity=4, price="99"), fill(D1, quantity=6, price="101")])

    assert run(live, entry(price="100.2")).findings == ()


def test_shares_that_were_not_filled_are_a_difference() -> None:
    live = Records([signal(D1, 10)], [order(D1)], [fill(D1, quantity=7)])

    assert only(run(live, entry())).title == "another size"


@pytest.mark.parametrize(
    ("side", "price", "title"),
    [
        ("BUY", "100.02", None),  # worse by exactly the slippage
        ("BUY", "100.021", "worse"),
        ("BUY", "99", None),  # better by exactly 1%
        ("BUY", "98.99", "better"),
        ("SELL", "99.98", None),
        ("SELL", "99.97", "worse"),
        ("SELL", "101", None),
        ("SELL", "101.01", "better"),
    ],
)
def test_the_tolerance_of_a_price(side: str, price: str, title: str | None) -> None:
    def day(at: str) -> Records:
        return Records([signal(D1, 10)], [order(D1, action=side)], [fill(D1, side, price=at, reason=None)])

    found = run(day(price), day("100"), held={"KO": Decimal(10 if side == "SELL" else 0)})

    if title is None:
        assert found.findings == ()
    else:
        assert only(found).title == "another price"
        assert title in only(found).text


def test_filled_on_one_side_only() -> None:
    unfilled = Records([signal(D1, 10)], [order(D1)])

    assert only(run(unfilled, entry())).title == "filled only in the backtest"
    assert only(run(entry(), unfilled)).title == "filled only by Atlas"


def test_another_reason_of_a_closing() -> None:
    held = {"KO": Decimal(10)}

    found = only(
        run(
            Records(fills=[fill(D2, "SELL", reason="take_profit")]),
            Records(fills=[fill(D2, "SELL", reason="stop_loss")]),
            held=held,
        )
    )

    assert found.title == "another closing"
    assert found.text == "Atlas closed because of take profit. The backtest closed because of stop loss."


def test_a_stop_is_still_compared_after_a_morning_without_a_run() -> None:
    live = Records([signal(D1, None, "missed", "off")], fills=[fill(D1, "SELL", price="90", reason="stop_loss")])
    backtest = Records([signal(D1, 10, "no_delta")], fills=[fill(D1, "SELL", price="95", reason="stop_loss")])

    found = run(live, backtest, held={"KO": Decimal(10)})

    assert [item.title for item in found.differences] == ["another price"]


@pytest.mark.parametrize("reason", ["operator", "kill_switch", "outside"])
def test_a_closing_that_the_strategy_did_not_decide_is_explained(reason: str) -> None:
    live = joined(entry(), Records(fills=[fill(D2, "SELL", reason=reason)]))
    backtest = joined(entry(), leave(D4))

    found = run(live, backtest)

    assert found.differences == []
    assert (found.findings[0].title, found.findings[0].cause) == ("closed outside the strategy", reason)
    # It ends when the backtest is flat too, and counts neither way.
    assert [(trade.last, trade.result) for trade in found.trades] == [(D4, TradeResult.LEFT_OUT)]
    assert all(item.explained for item in found.findings)


def test_later_days_follow_the_first_difference_until_both_are_flat() -> None:
    # Atlas missed the entry. Its exit then exists only in the backtest.
    live = Records([signal(D1, 10, "rejected", "price_cap"), signal(D3, 0, "no_delta")])
    backtest = joined(entry(), leave(D3))
    live = Records([*live.signals, signal(D4, 10)], [order(D4)], [fill(D4, price="120")])
    backtest = joined(backtest, entry(D4, price="100"))

    found = run(live, backtest)

    assert [(item.day, item.follows) for item in found.findings] == [(D1, None), (D3, D1), (D4, None)]
    assert [item.day for item in found.differences] == [D1, D4]
    assert [trade.result for trade in found.trades] == [TradeResult.DIFFERENT]


def test_following_from_an_explained_finding_is_explained() -> None:
    found = run(Records(), joined(entry(), leave(D3)))

    assert found.differences == []
    assert all(item.explained for item in found.findings)
    assert [trade.result for trade in found.trades] == [TradeResult.LEFT_OUT]


def test_a_position_from_before_is_left_out_of_the_trades() -> None:
    both = leave(D2)

    found = run(both, both, held={"KO": Decimal(10)})

    assert [trade.result for trade in found.trades] == [TradeResult.LEFT_OUT]


def test_a_reversal_ends_one_trade_and_begins_the_next() -> None:
    turn = Records([signal(D2, -10)], [order(D2, 20, "SELL")], [fill(D2, "SELL", 20, reason="reversal")])
    both = joined(entry(), turn, Records([signal(D4, 0)], [order(D4)], [fill(D4, reason="signal")]))

    found = run(both, both)

    assert [(trade.first, trade.last) for trade in found.trades] == [(D1, D2), (D2, D4)]
    assert {trade.result for trade in found.trades} == {TradeResult.MATCHED}


def test_a_rebalance_with_a_difference_does_not_match() -> None:
    live = Records([signal(D1, 10)], [order(D1)], [fill(D1, price="105")])

    assert [rebalance.result for rebalance in run(live, entry()).rebalances] == [TradeResult.DIFFERENT]

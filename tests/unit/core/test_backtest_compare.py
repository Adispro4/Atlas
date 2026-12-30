"""The comparison of saved runs: trades and settings, against cases worked out by hand."""

from __future__ import annotations

from typing import Any

import pytest

from src.core.backtest_compare import RunData, compare_runs, compare_trades, same_value
from src.core.backtest_results import Run


def trade(number: int = 1, **values: Any) -> dict[str, Any]:
    return {
        "run_id": "r",
        "number": number,
        "strategy": "dip",
        "symbol": "AAA",
        "side": "long",
        "quantity": 10.0,
        "price_currency": "USD",
        "entry_day": "2026-02-02",
        "entry_price": 100.0,
        "exit_day": "2026-02-05",
        "exit_price": 101.0,
        "exit_reason": "stop_loss",
        "price_pnl_gbp": 8.0,
        "currency_pnl_gbp": 0.5,
        "commission_gbp": 1.0,
        "price_pnl_usd": 10.0,
        "currency_pnl_usd": 0.0,
        "commission_usd": 1.3,
    } | values


def run(
    run_id: str = "a",
    first: str = "2026-02-02",
    last: str = "2026-03-13",
    settings: dict[str, Any] | None = None,
    **request: Any,
) -> Run:
    return Run(
        run_id=run_id,
        label=None,
        status="finished",
        error=None,
        notices=(),
        created_at="2026-03-16T00:00:00+00:00",
        finished_at=None,
        progress_day=None,
        first_day=first,
        last_day=last,
        code_version="abc",
        request={"strategies": [{"name": "dip", "version": 1}], "start": first} | request,
        settings=settings or {"risk": {"daily_loss_limit_usd": 2000}},
        initial_equity=80000.0,
        metrics={"GBP": {"start_equity": 80000.0, "end_equity": 81000.0, "total_return": 0.0125}},
        release_id=None,
    )


def strategy(**values: Any) -> dict[str, Any]:
    return {
        "strategy": "dip",
        "parameters": {"long": {"stop": {"percent": 5.0}}},
        "symbols": ["AAA"],
        "extra_symbols": [],
        "schedule": "daily",
        "weight": 0.5,
        "source_hash": "f" * 64,
    } | values


def data(one: Run | None = None, trades: list[dict[str, Any]] | None = None, **values: Any) -> RunData:
    return RunData(
        run=one or run(),
        strategies=values.get("strategies", [strategy()]),
        symbols=values.get("symbols", [{"symbol": "AAA", "data_hash": "1" * 64}]),
        equity=[],
        trades=trades or [],
    )


def test_numbers_that_differ_in_the_last_digits_are_the_same() -> None:
    assert same_value(1.0, 1.0 + 1e-12)
    assert same_value(0.0, 1e-7)
    assert not same_value(1.0, 1.001)
    assert not same_value(True, 1)
    assert not same_value(None, 0.0)
    assert same_value([1.0, {"a": 2}], [1.0, {"a": 2}])


def test_the_same_trades_are_counted_and_not_listed() -> None:
    found = compare_trades([trade()], [trade(7, run_id="other")])
    assert found == {"same": 1, "only_first": [], "only_second": [], "different": []}


def test_a_changed_trade_says_what_differs() -> None:
    [item] = compare_trades([trade()], [trade(exit_price=102.0, exit_reason="signal")])["different"]
    assert item["differences"] == [
        {"name": "Exit price", "first": 101.0, "second": 102.0},
        {"name": "Why it closed", "first": "stop_loss", "second": "signal"},
    ]
    assert "run_id" not in item["first"]


@pytest.mark.parametrize("column", ["strategy", "symbol", "side", "entry_day"])
def test_another_key_is_another_trade(column: str) -> None:
    other = {column: "short" if column == "side" else "2026-02-03"}
    found = compare_trades([trade()], [trade(**other)])
    assert (len(found["only_first"]), len(found["only_second"]), found["different"]) == (1, 1, [])


def test_a_second_trade_with_the_same_key_is_not_lost() -> None:
    first = [trade(1), trade(2, exit_price=105.0)]
    # The identical one is matched whatever the order is.
    found = compare_trades(first, [trade(1, exit_price=105.0), trade(2)])
    assert (found["same"], found["different"]) == (2, [])
    found = compare_trades(first, [trade()])
    assert (found["same"], [t["exit_price"] for t in found["only_first"]]) == (1, [105.0])
    found = compare_trades(first, [trade(1), trade(2, exit_price=106.0), trade(3, exit_price=107.0)])
    assert (found["same"], len(found["different"]), len(found["only_second"])) == (1, 1, 1)


def test_only_what_differs_is_listed_in_words() -> None:
    other = data(
        run("b", settings={"risk": {"daily_loss_limit_usd": 1000}}),
        strategies=[strategy(parameters={"long": {"stop": {"percent": 7.5}}}, weight=0.25)],
        symbols=[{"symbol": "AAA", "data_hash": "2" * 64}],
    )
    found = compare_runs([data(), other], "GBP")
    assert {row["name"]: row["values"] for row in found["settings"]} == {
        "Strategy dip: weight (% of the money)": [50.0, 25.0],
        "Strategy dip: number long.stop.percent": [5.0, 7.5],
        "Setting, risk: daily loss limit usd": [2000, 1000],
        "Stored prices of AAA (fingerprint)": ["1" * 12, "2" * 12],
    }


def test_a_strategy_that_only_one_run_has_is_said_once() -> None:
    other = data(run("b"), strategies=[strategy(), strategy(strategy="rise")])
    names = [row["name"] for row in compare_runs([data(), other], "GBP")["settings"]]
    assert names == ["Strategy rise: in the run"]


@pytest.mark.parametrize("column", ["first_bar", "last_bar"])
def test_stored_prices_over_other_bars_are_not_compared(column: str) -> None:
    """Another warm-up or another end gives another fingerprint, even of the same prices."""
    other = data(run("b"), symbols=[{"symbol": "AAA", "data_hash": "2" * 64, column: "2026-01-05"}])
    assert compare_runs([data(), other], "GBP")["settings"] == []


def test_stored_prices_of_a_symbol_that_one_run_lacks_are_not_listed() -> None:
    other = data(run("b"), symbols=[{"symbol": "BBB", "data_hash": "2" * 64}])
    assert compare_runs([data(), other], "GBP")["settings"] == []


def test_figures_stand_side_by_side() -> None:
    found = compare_runs([data(), data(run("b")), data(run("c"))], "GBP")
    figures = {row["key"]: row["values"] for row in found["figures"]}
    assert figures["end_equity"] == [81000.0] * 3
    assert figures["trades"] == [0, 0, 0]
    assert found["trades"] is None  # only two runs have their trades compared


@pytest.mark.parametrize("number", [1, 5])
def test_two_to_four_runs_can_be_compared(number: int) -> None:
    with pytest.raises(ValueError, match="two, three or four"):
        compare_runs([data()] * number, "GBP")


def test_over_different_days_only_the_shared_ones_are_compared() -> None:
    long = data(
        run("a", first="2026-02-02", last="2026-03-13"),
        [
            trade(1, entry_day="2026-02-03", exit_day="2026-02-04"),  # before the other run began
            trade(2, entry_day="2026-02-17", exit_day="2026-02-18"),  # in both
            trade(3, entry_day="2026-02-26", exit_day="2026-03-10"),  # still open when the other ended
            trade(4, entry_day="2026-03-09", exit_day="2026-03-10"),  # after the other ended
        ],
    )
    short = data(
        run("b", first="2026-02-16", last="2026-02-27"),
        [
            trade(1, entry_day="2026-02-17", exit_day="2026-02-18"),
            trade(2, entry_day="2026-02-20", exit_day="2026-02-23"),
        ],
    )
    found = compare_runs([long, short], "GBP")["trades"]
    assert found["period"] == {"from": "2026-02-16", "to": "2026-02-27"}
    assert (found["same"], found["only_first"], found["different"]) == (1, [], [])
    assert [t["entry_day"] for t in found["only_second"]] == ["2026-02-20"]
    assert found["left_out"] == 3
    assert "cover different days" in found["notes"][0]


def test_runs_without_a_shared_day_say_so() -> None:
    other = data(run("b", first="2026-04-01", last="2026-04-30"))
    found = compare_runs([data(), other], "GBP")["trades"]
    assert (found["period"], found["notes"]) == (None, ["The two runs have no day in common."])

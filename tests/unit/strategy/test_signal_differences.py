"""The days on which the prices of two providers make a strategy decide differently (R90)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from src.strategy import signal_differences
from src.strategy.building import preview
from src.strategy.definition import read_draft
from src.strategy.signal_differences import signal_differences as differences
from src.strategy.signal_differences import symbols_of
from tests.unit.strategy.built import CLOSE, above, number, ranked, side, single
from tests.unit.strategy.test_components import frame, walk


if TYPE_CHECKING:
    from src.strategy.definition import StrategyDraft


PROVIDERS = ("ibkr", "yahoo")


def days_of(bars: pd.DataFrame) -> list[str]:
    return [stamp.date().isoformat() for stamp in bars.index]


def with_close(bars: pd.DataFrame, **changes: float) -> pd.DataFrame:
    """*bars* with other closes at the positions of *changes*, such as ``day3=99``."""
    made = bars.copy()
    for name, value in changes.items():
        made.iloc[int(name.removeprefix("day")), made.columns.get_loc("close")] = value
    return made


def draft(**values: Any) -> StrategyDraft:
    definition = single("s", **values) if values else single("s")
    return read_draft({"symbol": "AAA", "definition": definition})


def test_equal_prices_differ_on_no_day() -> None:
    bars = frame([99.0, 101.0, 99.0, 102.0])

    answer = differences(draft(), PROVIDERS, {"AAA": bars}, {"AAA": bars.copy()})

    [rule] = answer["rules"]
    assert answer["ok"]
    assert (answer["days"], answer["differing_days"], rule["both"]) == (4, 0, 2)
    assert rule["only_first"] == rule["only_second"] == []
    assert answer["compared"] == "rules"
    assert (answer["first_day"], answer["last_day"]) == (days_of(bars)[0], days_of(bars)[-1])


def test_one_side_names_the_known_days_and_the_closes_of_both() -> None:
    bars = frame([99.0, 101.0, 99.0, 102.0, 99.0])
    other = with_close(bars, day1=100.0, day4=100.5)
    days = days_of(bars)

    answer = differences(draft(), PROVIDERS, {"AAA": bars}, {"AAA": other})

    [rule] = answer["rules"]
    assert rule["rule"] == "the rule to buy"
    assert rule["only_first"] == [{"day": days[1], "first_close": 101.0, "second_close": 100.0}]
    assert rule["only_second"] == [{"day": days[4], "first_close": 99.0, "second_close": 100.5}]
    assert (rule["both"], answer["differing_days"]) == (1, 2)


def test_both_sides_and_their_closing_rules_are_compared() -> None:
    values = {
        "long": side(above(CLOSE, number(100)), close_when=above(CLOSE, number(110))),
        "short": side(above(number(90), CLOSE)),
    }
    short = {
        "when": values["short"]["when"],
        "stop": {"type": "percent", "percent": 5},
        "target": {"type": "percent", "percent": 10},
    }
    bars = frame([99.0, 111.0, 89.0])
    other = with_close(bars, day1=109.0, day2=95.0)

    answer = differences(draft(long=values["long"], short=short), PROVIDERS, {"AAA": bars}, {"AAA": other})

    found = {rule["rule"]: rule for rule in answer["rules"]}
    assert set(found) == {"the rule to buy", "the rule to close a long position", "the rule to sell short"}
    assert [row["day"] for row in found["the rule to close a long position"]["only_first"]] == [days_of(bars)[1]]
    assert [row["day"] for row in found["the rule to sell short"]["only_first"]] == [days_of(bars)[2]]
    assert found["the rule to buy"]["only_first"] == []


def test_another_symbol_in_a_condition_makes_a_difference() -> None:
    when = above({"type": "price", "symbol": "BBB"}, number(100))
    bars = frame([50.0, 51.0, 52.0, 53.0])
    other = frame([99.0, 101.0, 99.0, 99.0])
    changed = with_close(other, day1=99.0)

    answer = differences(draft(long=side(when)), PROVIDERS, {"AAA": bars, "BBB": other}, {"AAA": bars, "BBB": changed})

    [rule] = answer["rules"]
    assert answer["symbols"] == ["AAA", "BBB"]
    assert symbols_of(draft(long=side(when))) == ["AAA", "BBB"]
    # The bar of the other symbol of a day is seen on that day: both closed by the next session.
    assert [row["day"] for row in rule["only_first"]] == [days_of(bars)[1]]
    assert rule["only_first"][0]["first_close"] == 51.0


def test_days_that_one_provider_lacks_are_left_out_of_both() -> None:
    bars = frame([99.0, 101.0, 102.0, 99.0, 103.0])
    other = bars.drop(bars.index[[2]])

    answer = differences(draft(), PROVIDERS, {"AAA": bars}, {"AAA": other})

    assert answer["days"] == 4
    assert answer["left_out"] == {"ibkr": 1, "yahoo": 0}
    assert answer["differing_days"] == 0


def test_times_of_day_do_not_keep_two_providers_apart() -> None:
    bars = frame([99.0, 101.0])
    later = bars.set_axis(bars.index + pd.Timedelta(hours=5), axis=0)

    answer = differences(draft(), PROVIDERS, {"AAA": bars}, {"AAA": later})

    assert (answer["days"], answer["differing_days"]) == (2, 0)


def test_no_shared_day_is_said() -> None:
    one = frame([99.0, 101.0], first="2025-01-06")
    two = frame([99.0, 101.0], first="2026-01-05")

    answer = differences(draft(), PROVIDERS, {"AAA": one}, {"AAA": two})

    assert answer == {
        "ok": False,
        "problems": [{"field": "providers", "text": "The prices of ibkr and yahoo share no day for AAA."}],
    }


def test_a_symbol_without_bars_is_named_with_its_provider() -> None:
    answer = differences(draft(), PROVIDERS, {"AAA": frame([1.0])}, {"AAA": frame([1.0]).iloc[:0]})

    assert answer["problems"] == [{"field": "symbol", "text": "There are no stored daily prices of AAA from yahoo."}]


def test_a_missing_symbol_is_a_mistake_of_the_caller() -> None:
    with pytest.raises(KeyError):
        differences(draft(), PROVIDERS, {}, {})


def test_too_few_shared_days_for_the_warm_up_are_said() -> None:
    bars = frame([1.0, 2.0, 3.0])
    when = above(CLOSE, {"type": "sma", "days": 4})

    answer = differences(draft(long=side(when)), PROVIDERS, {"AAA": bars}, {"AAA": bars})

    assert answer["ok"] is False
    assert "needs 4 days" in answer["problems"][0]["text"]
    assert "share only 3 days of AAA" in answer["problems"][0]["text"]
    enough = frame([1.0, 2.0, 3.0, 4.0])
    assert differences(draft(long=side(when)), PROVIDERS, {"AAA": enough}, {"AAA": enough})["days"] == 1


def rank_draft(**values: Any) -> StrategyDraft:
    return read_draft({"definition": ranked("r", **values)})


def rank_bars(**changes: dict[str, float]) -> dict[str, pd.DataFrame]:
    bars = {
        "AAA": frame([10.0, 10.0, 13.0, 13.0, 13.0]),
        "BBB": frame([10.0, 10.0, 12.0, 12.0, 12.0]),
        "CCC": frame([10.0, 10.0, 11.0, 11.0, 11.0]),
    }
    return {symbol: with_close(found, **changes.get(symbol, {})) for symbol, found in bars.items()}


def test_a_ranked_list_is_compared_by_what_it_would_hold() -> None:
    days = days_of(rank_bars()["AAA"])

    answer = differences(rank_draft(), PROVIDERS, rank_bars(), rank_bars(CCC={"day2": 14.0}))

    held = {rule["rule"]: rule for rule in answer["rules"]}
    assert answer["kind"] == "ranked"
    assert answer["compared"] == "holdings"
    assert answer["days"] == 3
    # The change over 2 days on the third day: CCC is the best with 40 percent on the second provider only.
    assert [row["day"] for row in held["holding CCC"]["only_second"]] == [days[2]]
    assert [row["day"] for row in held["holding BBB"]["only_first"]] == [days[2]]
    assert held["holding BBB"]["only_first"][0] == {"day": days[2], "first_close": 12.0, "second_close": 12.0}
    assert held["holding AAA"]["only_first"] == held["holding AAA"]["only_second"] == []


def test_a_ranked_list_uses_the_days_that_all_of_its_symbols_have_at_both() -> None:
    second = rank_bars()
    second["BBB"] = second["BBB"].drop(second["BBB"].index[[3]])

    answer = differences(rank_draft(), PROVIDERS, rank_bars(), second)

    assert answer["days"] == 2
    assert answer["left_out"] == {"ibkr": 1, "yahoo": 1}


def test_a_ranked_list_without_a_shared_day_is_said() -> None:
    second = rank_bars()
    second["CCC"] = frame([10.0], first="2020-01-06")

    answer = differences(rank_draft(), PROVIDERS, rank_bars(), second)

    assert answer["problems"][0]["text"] == "The prices of ibkr and yahoo share no day for all of AAA, BBB, CCC."


def test_a_long_list_is_compared_by_the_days_on_which_each_symbol_qualifies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signal_differences, "HOLDINGS_BUDGET", 5)
    only_if = above(CLOSE, number(11.5))

    answer = differences(rank_draft(only_if=only_if), PROVIDERS, rank_bars(), rank_bars(CCC={"day2": 14.0}))

    found = {rule["rule"]: rule for rule in answer["rules"]}
    assert answer["compared"] == "qualifying days"
    assert [row["day"] for row in found["whether CCC qualifies"]["only_second"]] == [days_of(rank_bars()["AAA"])[2]]
    assert found["whether AAA qualifies"]["both"] == 3


def test_the_holdings_are_those_that_the_preview_shows_for_each_day() -> None:
    first = {symbol: walk(12, seed) for seed, symbol in enumerate(("AAA", "BBB", "CCC"))}
    second = {symbol: walk(12, seed + 7) for seed, symbol in enumerate(("AAA", "BBB", "CCC"))}
    wanted = rank_draft()

    answer = differences(wanted, PROVIDERS, first, second)

    def shown(bars: dict[str, pd.DataFrame], last: int) -> set[str]:
        ranking = preview(wanted, {symbol: found.iloc[: last + 1] for symbol, found in bars.items()})["ranking"]
        return {row["symbol"] for row in ranking if row["held"]}

    days = days_of(first["AAA"])
    differing = set()
    for position in range(wanted.definition.bars_needed - 1, len(days)):
        if shown(first, position) != shown(second, position):
            differing.add(days[position])
    found = {row["day"] for rule in answer["rules"] for key in ("only_first", "only_second") for row in rule[key]}
    assert differing
    assert found == differing
    assert answer["differing_days"] == len(differing)


def test_all_symbols_that_a_provider_lacks_are_named_together() -> None:
    empty = {symbol: found.iloc[:0] for symbol, found in rank_bars().items()}

    answer = differences(rank_draft(), PROVIDERS, rank_bars(), empty)

    assert answer["problems"] == [
        {"field": "symbol", "text": "There are no stored daily prices of AAA, BBB, CCC from yahoo."}
    ]

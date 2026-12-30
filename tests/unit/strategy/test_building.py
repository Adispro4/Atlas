"""Where the rules of a draft were true (``preview``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from src.strategy.building import check_draft, preview
from src.strategy.models import PositionView
from src.strategy.rule_strategy import RuleStrategy
from tests.unit.strategy.built import CLOSE, above, below, number, ranked, side, single
from tests.unit.strategy.test_components import frame, walk


if TYPE_CHECKING:
    import pandas as pd

    from src.strategy.definition import StrategyDraft


SMA3 = {"type": "sma", "days": 3}
# Days 5 to 12 January 2026 without the weekend. SMA(3) from the third: 11, 12.67, 11.67, 12.67.
BARS = frame([10.0, 12, 11, 15, 9, 14])
DAYS = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12"]
IDX_CLOSE = {"type": "price", "symbol": "IDX"}


def draft(definition: dict[str, Any], symbol: str = "AAA") -> StrategyDraft:
    found, problems = check_draft({"definition": definition, "symbol": symbol})
    assert found is not None, problems
    return found


def of(definition: dict[str, Any], bars: pd.DataFrame = BARS, **others: pd.DataFrame) -> dict[str, Any]:
    return preview(draft(definition), {"AAA": bars, **others})


def test_each_side_has_the_days_of_its_rule_and_both_those_of_both() -> None:
    rules = single(long=side(above(CLOSE, SMA3)), short=side(above(CLOSE, number(13))))

    found = of(rules)

    assert (found["first_day"], found["last_day"], found["days"]) == (DAYS[2], DAYS[5], 4)
    assert found["sides"]["long"] == {"opens": [DAYS[3], DAYS[5]], "closes": None}
    assert found["sides"]["short"]["opens"] == [DAYS[3], DAYS[5]]
    assert found["both"] == [DAYS[3], DAYS[5]]
    assert "not what would have been traded" in found["note"]


def test_the_closing_rule_counts_from_the_first_day_only() -> None:
    rules = single(long=side(above(CLOSE, SMA3), close_when=below(CLOSE, number(12))))

    found = of(rules)

    # The close of the first day is 10, but the strategy could not decide yet.
    assert found["sides"]["long"]["closes"] == [DAYS[2], DAYS[4]]
    assert found["both"] == []
    assert list(found["sides"]) == ["long"]


def test_the_first_day_is_bar_number_bars_needed() -> None:
    found = of(single(long=side(above(CLOSE, SMA3))), BARS.iloc[:3])

    assert (found["first_day"], found["last_day"], found["days"]) == (DAYS[2], DAYS[2], 1)


@pytest.mark.parametrize("length", [0, 1, 2])
def test_too_few_bars_give_nothing(length: int) -> None:
    rules = single(long=side(above(CLOSE, SMA3), close_when=below(CLOSE, number(99))), short=side(below(CLOSE, SMA3)))

    found = of(rules, BARS.iloc[:length])

    assert (found["first_day"], found["last_day"], found["days"], found["both"]) == (None, None, 0, [])
    assert found["sides"] == {"long": {"opens": [], "closes": []}, "short": {"opens": [], "closes": None}}


def test_another_symbol_is_read_and_its_later_bars_are_not_seen() -> None:
    rules = single(long=side({"type": "all", "conditions": [above(CLOSE, SMA3), above(IDX_CLOSE, number(100))]}))
    index = frame([101.0, 101, 101, 99, 101, 101])

    assert of(rules, IDX=index)["sides"]["long"]["opens"] == [DAYS[5]]

    # The newest bar of the other symbol is a day after that of the traded one, which must not use it.
    later = frame([101.0, 101, 101, 101, 101, 99])
    found = of(single(long=side(above(IDX_CLOSE, number(100)))), BARS.iloc[:5], IDX=later)
    assert found["sides"]["long"]["opens"] == DAYS[:5]


def test_the_first_day_waits_for_the_bars_of_another_symbol() -> None:
    rules = single(long=side({"type": "all", "conditions": [above(CLOSE, SMA3), above(IDX_CLOSE, number(1))]}))

    found = of(rules, IDX=frame([5.0, 5, 5], first="2026-01-08"))
    assert (found["first_day"], found["days"]) == (DAYS[5], 1)

    never = of(rules, IDX=frame([5.0, 5], first="2026-01-09"))
    assert (never["first_day"], never["days"]) == (None, 0)


def test_the_bars_of_every_symbol_are_needed() -> None:
    with pytest.raises(KeyError):
        of(single(long=side(above(IDX_CLOSE, number(1)))))


def test_it_says_the_same_as_the_strategy_day_by_day() -> None:
    bars = walk(150, seed=7)
    fast, slow = {"type": "sma", "days": 5}, {"type": "sma", "days": 12}
    rules = single(
        long=side({"type": "crosses_above", "left": fast, "right": slow}, close_when=below(CLOSE, fast)),
        short=side(below(CLOSE, {"type": "sma", "days": 8}), close_when=above(CLOSE, fast)),
    )
    strategy = RuleStrategy(rules)

    found = of(rules, bars)

    opened: dict[int, list[str]] = {1: [], -1: []}
    closed: dict[str, list[str]] = {"long": [], "short": []}
    for end in range(strategy.min_warmup_bars, len(bars) + 1):
        seen, day = bars.iloc[:end], bars.index[end - 1].date().isoformat()
        strategy.position = None
        if signal := strategy.generate_signals(seen)["signal"]:
            opened[signal].append(day)
        for held in ("long", "short"):
            strategy.position = PositionView(held, 1, 100, 1)  # type: ignore[arg-type]
            if strategy.exit_reason(seen) is not None:
                closed[held].append(day)

    both = set(found["both"])
    for name, sign in (("long", 1), ("short", -1)):
        assert [day for day in found["sides"][name]["opens"] if day not in both] == opened[sign]
        assert found["sides"][name]["closes"] == closed[name]
        assert opened[sign]
        assert closed[name]


# ── A ranked list ────────────────────────────────────────────────────────────

UNIVERSE = {
    "AAA": frame([10.0, 10, 11, 11]),
    "BBB": frame([10.0, 10, 13, 9]),
    "CCC": frame([10.0, 10, 12, 12]),
}


def of_list(universe: dict[str, pd.DataFrame] = UNIVERSE, **values: Any) -> dict[str, Any]:
    return preview(draft(ranked(**values), symbol=""), universe)


def test_a_list_counts_the_days_each_symbol_qualified_and_ranks_the_newest() -> None:
    found = of_list(only_if=above(CLOSE, number(10.5)))

    assert (found["first_day"], found["last_day"], found["days"], found["hold"]) == (DAYS[2], DAYS[3], 2, 2)
    assert found["symbols"] == [
        {"symbol": "AAA", "days": 2, "qualified": 2},
        {"symbol": "BBB", "days": 2, "qualified": 1},
        {"symbol": "CCC", "days": 2, "qualified": 2},
    ]
    assert [(row["symbol"], row["qualifies"], row["held"]) for row in found["ranking"]] == [
        ("CCC", True, True),
        ("AAA", True, True),
        ("BBB", False, False),
    ]
    assert [row["value"] for row in found["ranking"]] == pytest.approx([20, 10, -10])


def test_equal_values_keep_the_order_of_the_list() -> None:
    same = dict.fromkeys(("CCC", "BBB", "AAA"), UNIVERSE["AAA"])

    assert [row["symbol"] for row in of_list(same)["ranking"] if row["held"]] == ["AAA", "BBB"]


def test_a_symbol_without_the_newest_bar_or_with_too_few_is_left_out_of_the_ranking() -> None:
    found = of_list(UNIVERSE | {"AAA": UNIVERSE["AAA"].iloc[:3], "BBB": UNIVERSE["BBB"].iloc[-2:]})

    rows = {row["symbol"]: row for row in found["ranking"]}
    assert (rows["AAA"]["held"], rows["AAA"]["value"], rows["AAA"]["missing"]) == (False, None, "no price on this day")
    assert (rows["BBB"]["held"], rows["BBB"]["missing"]) == (False, "too few prices yet")
    assert rows["CCC"]["held"]
    assert found["symbols"][1] == {"symbol": "BBB", "days": 0, "qualified": 0}


def test_a_list_with_too_few_bars_gives_nothing() -> None:
    found = of_list({symbol: bars.iloc[:2] for symbol, bars in UNIVERSE.items()})

    assert (found["first_day"], found["last_day"], found["days"]) == (None, None, 0)
    assert (found["symbols"], found["ranking"]) == ([], [])

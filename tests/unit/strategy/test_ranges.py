"""The numbers of a definition, and the ranges over which they are tried."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from pydantic import ValidationError

from src.strategy.ranges import Range, check_ranges, numbers_of, template, value_at, with_numbers
from tests.unit.strategy.built import CLOSE, above, below, ranked, side, single


def sma(days: int) -> dict[str, Any]:
    return {"type": "sma", "days": days}


DEFINITION = single(
    long=side({"type": "all", "conditions": [above(CLOSE, sma(200)), below(CLOSE, sma(5))]}, close_after=3)
)


def by_path(definition: dict[str, Any]) -> dict[str, Any]:
    return {number.path: number for number in numbers_of(definition)}


def test_every_number_that_is_set_is_listed_with_its_place_and_limits() -> None:
    numbers = by_path(DEFINITION)

    assert set(numbers) == {
        "long.when.conditions.0.right.days",
        "long.when.conditions.1.right.days",
        "long.stop.percent",
        "long.target.percent",
        "long.close_after",
        "size.percent",
    }
    days = numbers["long.when.conditions.0.right.days"]
    assert days.where == "Long, Open when, Condition 1, Compared with: SMA(200)"
    assert (days.title, days.value, days.whole, days.min, days.max) == ("Days", 200, True, 1, 500)
    percent = numbers["size.percent"]
    assert (percent.where, percent.value, percent.whole, percent.above, percent.max) == (
        "Size: 100% of its capital", 100.0, False, 0, 100,
    )  # fmt: skip
    assert numbers["long.close_after"].where == "Long"


def test_the_numbers_of_a_ranked_list_are_listed() -> None:
    numbers = by_path(ranked())

    assert numbers["hold"].where == ""
    assert numbers["rank_by.days"].where.startswith("Rank by: ")
    assert "invested" in numbers
    assert not any(path.startswith("symbols") for path in numbers)


@pytest.mark.parametrize(
    "values",
    [(1, 2), (1, 1, 2), (3, 2, 1), (1.0, float("nan"), 3.0), (1, 2, float("inf")), (True, 2, 3)],
)
def test_a_range_needs_three_rising_numbers(values: tuple[Any, ...]) -> None:
    with pytest.raises(ValidationError):
        Range(paths=("long.close_after",), values=values)


@pytest.mark.parametrize("paths", [(), ("long.close_after", "long.close_after")])
def test_a_range_needs_different_paths(paths: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        Range(paths=paths, values=(1, 2, 3))


@pytest.mark.parametrize(
    ("path", "values", "text"),
    [
        ("long.nothing", (1, 2, 3), "not a number"),
        ("long.close_after", (0, 1, 2), "at least 1"),
        ("long.close_after", (1, 2, 1001), "at most 1000"),
        ("long.close_after", (1, 2.5, 3), "whole number"),
        ("long.stop.percent", (0, 1, 2), "more than 0"),
        ("long.stop.percent", (1, 2, 1000), "less than 1000"),
    ],
)
def test_a_value_outside_the_limits_is_refused(path: str, values: tuple[float, ...], text: str) -> None:
    [problem] = check_ranges(DEFINITION, [Range(paths=(path,), values=values)])

    assert problem["field"] == path
    assert text in problem["text"]


def test_ranges_must_be_there_be_apart_and_not_too_large() -> None:
    assert check_ranges(DEFINITION, [])[0]["field"] == "ranges"
    twice = Range(paths=("long.close_after",), values=(1, 2, 3))
    assert "two ranges" in check_ranges(DEFINITION, [twice, twice])[0]["text"]
    many = [
        Range(paths=("long.close_after",), values=tuple(range(1, 21))),
        Range(paths=("long.stop.percent",), values=tuple(range(1, 11))),
        Range(paths=("long.target.percent",), values=tuple(range(1, 11))),
    ]
    assert check_ranges(DEFINITION, many) == []
    many[0] = Range(paths=("long.close_after",), values=tuple(range(1, 22)))
    assert "2,100 combinations" in check_ranges(DEFINITION, many)[0]["text"]


def test_the_numbers_of_a_setting_are_put_into_a_copy() -> None:
    before = copy.deepcopy(DEFINITION)
    ranges = [
        Range(paths=("long.when.conditions.0.right.days", "long.when.conditions.1.right.days"), values=(5, 10.0, 20)),
        Range(paths=("size.percent",), values=(25, 50, 75)),
    ]

    changed = with_numbers(DEFINITION, ranges, (1, 0))

    assert before == DEFINITION
    assert value_at(changed, "long.when.conditions.0.right.days") == 10
    assert isinstance(value_at(changed, "long.when.conditions.1.right.days"), int)
    assert changed["size"]["percent"] == 25.0  # it was not in the definition, only its default
    with pytest.raises(ValueError, match="not a number"):
        with_numbers(DEFINITION, [Range(paths=("long.x",), values=(1, 2, 3))], (0,))


def test_two_versions_are_compared_without_the_ranged_numbers() -> None:
    path = "long.close_after"
    other = single(long=DEFINITION["long"] | {"close_after": 9})

    assert template(DEFINITION, [path]) == template(other, [path])
    assert template(DEFINITION, []) != template(other, [])
    with pytest.raises(ValueError, match="there is no"):
        template(DEFINITION, ["short.close_after"])

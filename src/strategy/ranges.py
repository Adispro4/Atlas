"""The numbers of a definition, and the ranges over which they are tried (R64).

A path names a number as ``problems_of()`` names a field, without the leading
``definition.``, such as ``long.when.conditions.0.right.days``. A range is one
or more paths with the same list of values, which move together.
"""

from __future__ import annotations

import math
import operator
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Any, get_args

from annotated_types import Ge, Gt, Le, Lt
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.strategy.components import Component
from src.strategy.definition import RankedDefinition, SingleDefinition


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from pydantic.fields import FieldInfo


__all__: list[str] = [
    "MOST_COMBINATIONS",
    "NumberField",
    "Range",
    "check_ranges",
    "numbers_of",
    "template",
    "value_at",
    "with_numbers",
]

MOST_COMBINATIONS = 2000
_LEAST_VALUES = 3


@dataclass(frozen=True)
class NumberField:
    """One number of a definition."""

    path: str
    title: str
    where: str
    """The parts around it in words. Empty for a number of the definition itself."""
    value: float | int
    whole: bool
    min: float | None = None
    above: float | None = None
    max: float | None = None
    below: float | None = None


class Range(BaseModel):
    """Values that one or more numbers take together."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    paths: tuple[str, ...] = Field(min_length=1)
    values: tuple[int | float, ...] = Field(min_length=_LEAST_VALUES)

    @field_validator("values", mode="before")
    @classmethod
    def _check_no_truth_values(cls, values: Any) -> Any:
        if isinstance(values, list | tuple) and any(isinstance(value, bool) for value in values):
            msg = "true and false are not numbers"
            raise ValueError(msg)
        return values

    @field_validator("values")
    @classmethod
    def _check_rising(cls, values: tuple[int | float, ...]) -> tuple[int | float, ...]:
        if any(later <= earlier for earlier, later in pairwise(values)):
            msg = "the values must rise, and none may be there twice"
            raise ValueError(msg)
        return values

    @field_validator("paths")
    @classmethod
    def _check_distinct(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(paths)) != len(paths):
            msg = "a path is in the range twice"
            raise ValueError(msg)
        return paths


def numbers_of(definition: dict[str, Any]) -> list[NumberField]:
    """Every number that is set in *definition*. Raises ``ValueError`` if it is not a definition."""
    return list(_numbers(_model(definition), (), ()))


def check_ranges(definition: dict[str, Any], ranges: Sequence[Range]) -> list[dict[str, str]]:
    """What is wrong with the *ranges* for *definition*, as ``problems_of()`` says it."""
    if not ranges:
        return [{"field": "ranges", "text": "give at least one range"}]
    numbers = {number.path: number for number in numbers_of(definition)}
    problems: list[dict[str, str]] = []
    used: set[str] = set()
    for wanted in ranges:
        for path in wanted.paths:
            number = numbers.get(path)
            if number is None:
                problems.append({"field": path, "text": "this is not a number of the strategy"})
            elif path in used:
                problems.append({"field": path, "text": "it is in two ranges"})
            else:
                problems += [{"field": path, "text": text} for text in _outside(number, wanted.values)]
            used.add(path)
    combinations = math.prod(len(wanted.values) for wanted in ranges)
    if combinations > MOST_COMBINATIONS:
        text = f"there are {combinations:,} combinations, and at most {MOST_COMBINATIONS:,} are possible"
        problems.append({"field": "ranges", "text": text})
    return problems


def with_numbers(definition: dict[str, Any], ranges: Sequence[Range], setting: Sequence[int]) -> dict[str, Any]:
    """A new definition with the value of each range that *setting* names, counted from 0."""
    whole = {number.path: number.whole for number in numbers_of(definition)}
    data = _model(definition).model_dump(mode="json")
    for wanted, place in zip(ranges, setting, strict=True):
        for path in wanted.paths:
            if path not in whole:
                msg = f"{path} is not a number of the strategy"
                raise ValueError(msg)
            value = wanted.values[place]
            _put(data, path, int(value) if whole[path] else float(value))
    return data


def template(definition: dict[str, Any], paths: Sequence[str]) -> dict[str, Any]:
    """*definition* with the numbers at *paths* replaced by ``None``, to compare two versions."""
    data = _model(definition).model_dump(mode="json")
    for path in paths:
        value_at(data, path)
        _put(data, path, None)
    return data


def value_at(definition: dict[str, Any], path: str) -> Any:
    """What is at *path*. Raises ``ValueError`` if the definition has no such place."""
    found: Any = definition
    for step in path.split("."):
        try:
            found = found[int(step)] if isinstance(found, list) else found[step]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            msg = f"there is no {path} in the strategy"
            raise ValueError(msg) from exc
    return found


def _put(data: dict[str, Any], path: str, value: float | None) -> None:
    before, _, last = path.rpartition(".")
    holder: Any = value_at(data, before) if before else data
    holder[int(last) if isinstance(holder, list) else last] = value


def _model(definition: dict[str, Any]) -> SingleDefinition | RankedDefinition:
    kind = definition.get("kind", "single")
    return (RankedDefinition if kind == "ranked" else SingleDefinition).model_validate(definition)


def _numbers(item: BaseModel, path: tuple[str, ...], titles: tuple[str, ...]) -> Iterator[NumberField]:
    for name, info in type(item).model_fields.items():
        value = getattr(item, name)
        title = info.title or name
        here = (*path, name)
        if isinstance(value, BaseModel):
            yield from _numbers(value, here, (*titles, title))
        elif isinstance(value, tuple):
            for place, entry in enumerate(value):
                if isinstance(entry, BaseModel):
                    words = f"{title.removesuffix('s')} {place + 1}"
                    yield from _numbers(entry, (*here, str(place)), (*titles, words))
        elif isinstance(value, int | float) and not isinstance(value, bool):
            where = ", ".join(titles)
            if where and isinstance(item, Component):
                where = f"{where}: {item.text()}"
            yield NumberField(".".join(here), title, where, value, _is_whole(info), **_limits(info))


def _is_whole(info: FieldInfo) -> bool:
    types = get_args(info.annotation) or (info.annotation,)
    return int in types and float not in types


def _limits(info: FieldInfo) -> dict[str, float]:
    limits: dict[str, float] = {}
    for item in info.metadata:
        if isinstance(item, Ge):
            limits["min"] = item.ge  # type: ignore[assignment]  # the models only have numbers
        elif isinstance(item, Gt):
            limits["above"] = item.gt  # type: ignore[assignment]
        elif isinstance(item, Le):
            limits["max"] = item.le  # type: ignore[assignment]
        elif isinstance(item, Lt):
            limits["below"] = item.lt  # type: ignore[assignment]
    return limits


def _outside(number: NumberField, values: Sequence[int | float]) -> Iterator[str]:
    """Why some of *values* cannot be the number."""
    if number.whole and (wrong := [value for value in values if not float(value).is_integer()]):
        yield f"it must be a whole number, not {wrong[0]:g}"
    limits: tuple[tuple[float | None, Callable[[float, float], bool], str], ...] = (
        (number.min, operator.ge, "at least"),
        (number.above, operator.gt, "more than"),
        (number.max, operator.le, "at most"),
        (number.below, operator.lt, "less than"),
    )
    for limit, fits, words in limits:
        if limit is not None and (wrong := [value for value in values if not fits(value, limit)]):
            yield f"it must be {words} {limit:g}, not {wrong[0]:g}"

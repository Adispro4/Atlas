"""Parts of definitions for the tests of built strategies."""

from __future__ import annotations

from typing import Any


CLOSE: dict[str, Any] = {"type": "price"}


def number(value: float) -> dict[str, Any]:
    return {"type": "number", "value": value}


def above(left: Any, right: Any) -> dict[str, Any]:
    return {"type": "above", "left": left, "right": right}


def below(left: Any, right: Any) -> dict[str, Any]:
    return {"type": "below", "left": left, "right": right}


def side(when: Any, **values: Any) -> dict[str, Any]:
    return {
        "when": when,
        "stop": {"type": "percent", "percent": 5},
        "target": {"type": "percent", "percent": 10},
    } | values


def single(name: str = "built", **values: Any) -> dict[str, Any]:
    return {"name": name, "kind": "single"} | (values or {"long": side(above(CLOSE, number(100)))})


def ranked(name: str = "ranks", **values: Any) -> dict[str, Any]:
    return {
        "name": name,
        "kind": "ranked",
        "symbols": ["AAA", "BBB", "CCC"],
        "rank_by": {"type": "change", "days": 2},
        "hold": 2,
    } | values

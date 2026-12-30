"""The templates of the builder (R56): drafts that only need a name, and a symbol or a list of symbols.

They are ordinary drafts, as ``check_draft`` reads them. The form opens one of
them, and from then on it is changed like any other strategy.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any


__all__: list[str] = ["TEMPLATES", "Template", "template_draft"]


@dataclass(frozen=True)
class Template:
    """One starting point of the builder."""

    key: str
    """Name in the address of the page."""
    title: str
    idea: str
    definition: dict[str, Any]
    """The rules, without a name and without symbols."""


def _value(kind: str, **fields: Any) -> dict[str, Any]:
    return {"type": kind, **fields}


_CLOSE = _value("price", of="close")


def _average(days: int) -> dict[str, Any]:
    return _value("sma", days=days)


def _one_symbol(long: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "single", "long": long, "size": {"type": "risk", "percent": 0.5}}


def _stop_and_target(atr_multiple: float, risk_multiple: float) -> dict[str, Any]:
    return {
        "entry": {"type": "open"},
        "stop": {"type": "atr", "multiple": atr_multiple, "days": 14},
        "target": {"type": "risk", "multiple": risk_multiple},
    }


TEMPLATES: tuple[Template, ...] = (
    Template(
        "moving_average_cross",
        "Moving average cross",
        "Buy when the average of 50 days rises above the average of 200 days, and leave when it falls below again.",
        _one_symbol(
            {
                "when": {"type": "crosses_above", "left": _average(50), "right": _average(200)},
                **_stop_and_target(3.0, 4.0),
                "close_when": {"type": "crosses_below", "left": _average(50), "right": _average(200)},
            }
        ),
    ),
    Template(
        "rsi_pullback",
        "RSI pullback",
        "In a rising market, buy after a short sharp fall and sell when the price has recovered.",
        _one_symbol(
            {
                "when": {
                    "type": "all",
                    "conditions": [
                        {"type": "above", "left": _CLOSE, "right": _average(200)},
                        {"type": "below", "left": _value("rsi", days=2), "right": _value("number", value=10)},
                    ],
                },
                **_stop_and_target(2.0, 3.0),
                "close_when": {"type": "above", "left": _value("rsi", days=2), "right": _value("number", value=60)},
                "close_after": 10,
            }
        ),
    ),
    Template(
        "breakout",
        "Breakout",
        "Buy when the close is higher than every close of the 20 days before, and leave when it falls back.",
        _one_symbol(
            {
                "when": {
                    "type": "above",
                    "left": _CLOSE,
                    "right": _value("ago", days=1, source=_value("highest", days=20, source=_CLOSE)),
                },
                **_stop_and_target(2.0, 3.0),
                "close_when": {"type": "below", "left": _CLOSE, "right": _average(20)},
            }
        ),
    ),
    Template(
        "momentum_ranking",
        "Momentum ranking",
        "Each month hold the symbols of a list that rose the most over the last six months.",
        {
            "kind": "ranked",
            "only_if": {"type": "above", "left": _CLOSE, "right": _average(200)},
            "rank_by": _value("change", days=126, source=_CLOSE),
            "best": "highest",
            "hold": 5,
            "weights": {"type": "equal"},
            "invested": 100.0,
            "frequency": "monthly",
        },
    ),
)


def template_draft(key: str) -> dict[str, Any] | None:
    """A new draft from the template *key*, or ``None`` if there is no such template."""
    for template in TEMPLATES:
        if template.key == key:
            return {
                "definition": deepcopy(template.definition),
                "symbol": "",
                "schedule": "daily",
                "idea": template.idea,
                "note": "",
            }
    return None

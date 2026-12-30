"""``build_strategy()``: a strategy runs with exactly the parameters it was given, or not at all."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, Field

from src.strategy.base import BaseStrategy
from src.strategy.parameters import ParameterError, build_strategy


class _Rule(BaseModel):
    indicator: str
    limit: float = 30.0


class _WithRules(BaseStrategy):
    class Parameters(BaseModel):
        length: int = Field(default=20, ge=2)
        rules: list[_Rule] = []

    name = property(lambda _self: "with_rules")
    timeframe = property(lambda _self: "1 day")  # type: ignore[assignment]
    min_warmup_bars = property(lambda self: self.parameters["length"])

    def generate_signals(self, data: Any) -> Any:
        raise NotImplementedError

    def on_fill(self, fill_event: dict[str, object]) -> None:
        pass


class _WithoutModel(_WithRules):
    Parameters = None  # type: ignore[assignment]


class _Forgetful(_WithRules):
    def __init__(self, _parameters: dict[str, Any] | None = None) -> None:
        super().__init__()


class _Closed(_WithRules):
    def __init__(self) -> None:
        super().__init__()


def test_defaults_are_filled_in_at_every_level() -> None:
    strategy = build_strategy(_WithRules, {"length": 50, "rules": [{"indicator": "rsi"}]})
    assert strategy.parameters == {"length": 50, "rules": [{"indicator": "rsi", "limit": 30.0}]}
    assert strategy.min_warmup_bars == 50
    assert build_strategy(_WithRules).parameters == {"length": 20, "rules": []}


def test_neither_the_caller_nor_the_strategy_can_change_them_later() -> None:
    given: dict[str, Any] = {"rules": [{"indicator": "rsi", "limit": 30.0}]}
    strategy = build_strategy(_WithRules, given)
    given["rules"][0]["limit"] = 1.0
    strategy.parameters["rules"].clear()
    assert strategy.parameters["rules"] == [{"indicator": "rsi", "limit": 30.0}]


@pytest.mark.parametrize(
    ("given", "message"),
    [
        ({"length": 1}, "length: Input should be greater than or equal to 2"),
        ({"length": "long"}, "length"),
        ({"rules": [{}]}, "rules.0.indicator: Field required"),
        ({"rules": [{"indicator": "rsi", "limit": float("inf")}]}, "invalid parameters"),
        ({"lenght": 50}, "unknown parameters of _WithRules: lenght"),
        ({"rules": [{"indicator": "rsi"}, {"indicator": "x", "min": 3}]}, "rules.1.min"),
    ],
)
def test_parameters_that_do_not_fit_are_refused(given: dict[str, Any], message: str) -> None:
    with pytest.raises(ParameterError, match=message):
        build_strategy(_WithRules, given)


def test_a_class_that_would_ignore_its_parameters_is_refused() -> None:
    assert build_strategy(_WithoutModel).parameters == {}
    with pytest.raises(ParameterError, match="no Parameters model"):
        build_strategy(_WithoutModel, {"length": 50})
    with pytest.raises(ParameterError, match="does not hand its parameters"):
        build_strategy(_Forgetful, {"length": 50})
    with pytest.raises(ParameterError, match="cannot be created"):
        build_strategy(_Closed)

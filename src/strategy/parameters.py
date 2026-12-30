"""Builds a strategy with its parameters, in the same way for the backtest and live trading."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from src.strategy.validation_gate import _discover_parameter_schema


if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from pydantic import BaseModel

    from src.strategy.base import BaseStrategy
    from src.strategy.base_universe import BaseUniverseStrategy


__all__: list[str] = ["ParameterError", "build_strategy"]


class ParameterError(ValueError):
    """The parameters do not fit the strategy, so it must not run."""


def build_strategy[S: BaseStrategy | BaseUniverseStrategy](
    strategy_class: type[S], given: Mapping[str, Any] | None = None
) -> S:
    """Create a strategy with the *given* parameters, checked by its ``Parameters`` model.

    The strategy receives every parameter of the model, with the defaults
    filled in, so ``strategy.parameters`` says exactly what it runs with.
    Raises ``ParameterError`` for a value that is invalid, unknown or
    missing, and if the strategy does not take its parameters.
    """
    name = strategy_class.__name__
    model = _discover_parameter_schema(strategy_class)
    if model is None:
        if given:
            msg = f"{name} has no Parameters model, so it takes no parameters"
            raise ParameterError(msg)
        return strategy_class()
    values = _checked(name, model, given or {})
    try:
        strategy = strategy_class(values)
    except Exception as exc:
        msg = f"{name} cannot be created with its parameters: {type(exc).__name__}: {exc}"
        raise ParameterError(msg) from exc
    if strategy.parameters != values:
        msg = f"{name} does not hand its parameters to super().__init__()"
        raise ParameterError(msg)
    return strategy


def _checked(name: str, model: type[BaseModel], given: Mapping[str, Any]) -> dict[str, Any]:
    """All parameters as plain JSON values."""
    try:
        values = model.model_validate(given).model_dump(mode="json")
        json.dumps(values, allow_nan=False)
    except ValidationError as exc:
        problems = [f"{'.'.join(map(str, error['loc'])) or 'parameters'}: {error['msg']}" for error in exc.errors()]
        msg = f"invalid parameters of {name}: {'; '.join(problems)}"
        raise ParameterError(msg) from exc
    except ValueError as exc:
        msg = f"invalid parameters of {name}: {exc}"
        raise ParameterError(msg) from exc
    if unknown := sorted(_dropped(given, values)):
        msg = f"unknown parameters of {name}: {', '.join(unknown)}"
        raise ParameterError(msg)
    return values


def _dropped(given: Any, kept: Any, path: str = "") -> Iterator[str]:
    """Names in *given* that the model ignored, at any depth."""
    if isinstance(given, dict) and isinstance(kept, dict):
        for key, value in given.items():
            if key in kept:
                yield from _dropped(value, kept[key], f"{path}{key}.")
            else:
                yield f"{path}{key}"
    elif isinstance(given, list) and isinstance(kept, list):
        for number, (before, after) in enumerate(zip(given, kept, strict=False)):
            yield from _dropped(before, after, f"{path}{number}.")

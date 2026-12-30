"""``ask_strategy()``: the closing rule first, then a new signal."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest

from src.strategy.base import BaseStrategy
from src.strategy.decision import CloseRequest, ask_strategy
from src.strategy.models import PositionView
from src.strategy.validation_gate import verify_strategy_determinism


BARS = pd.DataFrame({"close": [1.0, 2.0]})
HELD = PositionView("long", 10.0, 1.5, 3)


class _Rule(BaseStrategy):
    """Closes for *reason*, and notes what it saw."""

    name = property(lambda _self: "rule")
    timeframe = property(lambda _self: "1 day")  # type: ignore[assignment]
    min_warmup_bars = property(lambda _self: 1)

    def __init__(self, reason: Any = None) -> None:
        super().__init__()
        self.reason = reason
        self.seen: list[Any] = []

    def exit_reason(self, data: pd.DataFrame) -> Any:
        self.seen.append(("exit", self.position, dict(self.other_bars)))
        data["close"] = 0.0  # a careless strategy
        return self.reason

    def generate_signals(self, data: pd.DataFrame) -> Any:
        self.seen.append(("signal", self.position, float(data["close"].iloc[-1])))
        return {"signal": 0}

    def on_fill(self, fill_event: dict[str, object]) -> None:
        pass


def test_without_a_position_only_a_signal_is_asked_for() -> None:
    strategy = _Rule("always")
    assert ask_strategy(strategy, BARS, None) == {"signal": 0}
    assert strategy.seen == [("signal", None, 2.0)]


def test_a_closing_rule_that_holds_is_followed_by_the_signal() -> None:
    strategy = _Rule()
    assert ask_strategy(strategy, BARS, HELD, {"SPY": BARS}) == {"signal": 0}
    assert [(kind, position) for kind, position, _ in strategy.seen] == [("exit", HELD), ("signal", HELD)]
    assert list(strategy.seen[0][2]) == ["SPY"]
    assert strategy.seen[1][2] == 2.0  # the bars are as they were


def test_a_closing_rule_that_closes_ends_the_run() -> None:
    strategy = _Rule("  below its average ")
    assert ask_strategy(strategy, BARS, HELD) == CloseRequest("below its average")
    assert len(strategy.seen) == 1
    assert len(ask_strategy(_Rule("x" * 500), BARS, HELD).reason) == 200


@pytest.mark.parametrize("reason", ["", "  ", True, 5])
def test_an_invalid_reason_is_an_error_and_not_a_guess(reason: Any) -> None:
    with pytest.raises(TypeError, match="must return a text or None"):
        ask_strategy(_Rule(reason), BARS, HELD)


def test_a_strategy_without_closing_rule_or_extra_symbols() -> None:
    class Plain(_Rule):
        exit_reason = BaseStrategy.exit_reason

    strategy = Plain()
    assert (strategy.position, dict(strategy.other_bars), strategy.extra_symbols) == (None, {}, [])
    assert ask_strategy(strategy, BARS, HELD) == {"signal": 0}


def test_the_determinism_check_covers_the_closing_rule() -> None:
    class Steady(_Rule):
        def exit_reason(self, data: pd.DataFrame) -> str | None:
            assert self.position is not None
            return "gain" if data["close"].iloc[-1] > self.position.avg_entry_price else None

    class Moody(_Rule):
        def exit_reason(self, data: pd.DataFrame) -> str | None:
            self.seen.append(1)
            return f"asked {len(self.seen)} times"

    assert verify_strategy_determinism(Steady)
    assert not verify_strategy_determinism(Moody)

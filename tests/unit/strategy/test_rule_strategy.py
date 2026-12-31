"""The two classes that trade a definition built from components."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from pydantic import ValidationError

from src.strategy.models import PositionView, SignalOutput
from src.strategy.parameters import ParameterError, build_strategy
from src.strategy.rule_strategy import RankedRuleStrategy, RuleStrategy
from src.strategy.validation_gate import load_strategy_source, validate_strategy_source
from tests.unit.strategy.built import CLOSE, above, below, number, ranked, side, single
from tests.unit.strategy.test_components import frame, walk


RISING = frame([98.0, 99.0, 101.0])
FALLING = frame([98.0, 101.0, 99.0])


def answer(definition: dict[str, Any], bars: pd.DataFrame, position: PositionView | None = None) -> dict[str, Any]:
    strategy = RuleStrategy(definition)
    strategy.position = position
    found = dict(strategy.generate_signals(bars))
    SignalOutput.model_validate(found)
    return found


def test_it_opens_when_the_rule_is_true() -> None:
    found = answer(single(), RISING)

    assert (found["signal"], found["capital_share"]) == (1, 1.0)
    assert found["metadata"]["stop_loss_price"] == pytest.approx(101 * 0.95)
    assert found["metadata"]["take_profit_price"] == pytest.approx(101 * 1.1)
    assert found["metadata"]["values"] == {"the close": 101.0}
    assert "limit_price" not in found["metadata"]


def test_it_does_nothing_when_the_rule_is_false_and_says_why() -> None:
    found = answer(single(), FALLING)

    assert found["signal"] == 0
    assert found["metadata"]["reason"] == "no rule is true"


def test_a_short_position_has_its_stop_above_and_its_target_below() -> None:
    rules = single(short=side(below(CLOSE, number(100)), stop={"type": "amount", "amount": 4}, target={"type": "risk"}))
    found = answer(rules, FALLING)

    assert found["signal"] == -1
    assert found["metadata"]["stop_loss_price"] == 103
    assert found["metadata"]["take_profit_price"] == 87


def test_two_opposite_rules_that_are_both_true_open_nothing() -> None:
    rules = single(long=side(above(CLOSE, number(100))), short=side(above(CLOSE, number(99))))

    assert answer(rules, RISING)["metadata"]["reason"] == "the rules for long and short are both true"


def test_a_held_position_gets_no_new_signal() -> None:
    assert answer(single(), RISING, PositionView("long", 10, 99, 1))["metadata"]["reason"] == "it holds a position"


def test_a_limit_is_the_entry_from_which_stop_and_target_count() -> None:
    limit = {"type": "times", "left": CLOSE, "right": number(0.5)}
    found = answer(single(long=side(above(CLOSE, number(1)), entry={"type": "limit", "at": limit})), RISING)

    assert found["metadata"]["limit_price"] == 50.5
    assert found["metadata"]["stop_loss_price"] == pytest.approx(50.5 * 0.95)


@pytest.mark.parametrize(("sign", "level", "stop", "goal"), [(1, 110.0, 104.5, 121.0), (-1, 90.0, 94.5, 81.0)])
def test_a_breakout_waits_for_its_level(sign: int, level: float, stop: float, goal: float) -> None:
    at = {"type": "times", "left": CLOSE, "right": number(level / 101)}
    rules = side(above(CLOSE, number(1)), entry={"type": "level", "at": at})
    risky = {"type": "risk", "percent": 0.5}
    found = answer(single(**{"long" if sign > 0 else "short": rules}, size=risky), RISING)

    assert found["signal"] == sign
    assert found["metadata"]["entry_stop_price"] == pytest.approx(level)
    assert "limit_price" not in found["metadata"]
    assert found["metadata"]["stop_loss_price"] == pytest.approx(stop)
    assert found["metadata"]["take_profit_price"] == pytest.approx(goal)
    assert found["capital_share"] == pytest.approx(0.1), "loses 5% of what is invested at the level"
    SignalOutput.model_validate(found)


def test_a_stop_on_the_wrong_side_opens_nothing() -> None:
    wrong = {"type": "price", "at": {"type": "highest", "days": 3}}
    found = answer(single(long=side(above(CLOSE, number(1)), stop=wrong)), FALLING)

    assert found["signal"] == 0
    assert "is not between the stop-loss 101" in found["metadata"]["reason"]


def test_a_stop_that_cannot_be_calculated_opens_nothing() -> None:
    late = {"type": "price", "at": {"type": "lowest", "days": 9}}
    found = answer(single(long=side(above(CLOSE, number(1)), stop=late)), RISING)

    assert "cannot be calculated" in found["metadata"]["reason"]


@pytest.mark.parametrize(
    ("size", "shares", "share"),
    [
        ({"type": "capital", "percent": 40}, 1.0, 0.4),
        ({"type": "shares", "shares": 7}, 7.0, None),
        ({"type": "risk", "percent": 0.5}, 1.0, 0.1),  # loses 5% of what is invested
        ({"type": "risk", "percent": 20}, 1.0, 1.0),  # would need four times its capital
    ],
)
def test_sizes(size: dict[str, Any], shares: float, share: float | None) -> None:
    found = answer(single(long=side(above(CLOSE, number(1))), size=size), RISING)

    assert found["target_position_size"] == shares
    assert found["capital_share"] == (None if share is None else pytest.approx(share))


@pytest.mark.parametrize(
    ("bars", "held", "expected"),
    [
        (FALLING, PositionView("long", 5, 100, 1), "closing rule: the close is below 100"),
        (RISING, PositionView("long", 5, 100, 2), None),
        (RISING, PositionView("long", 5, 100, 3), "held for 3 trading days"),
        (FALLING, PositionView("short", 5, 100, 9), None),
        (FALLING, None, None),
    ],
)
def test_closing_rules_belong_to_the_side_that_is_held(
    bars: pd.DataFrame, held: PositionView | None, expected: str | None
) -> None:
    strategy = RuleStrategy(
        single(long=side(above(CLOSE, number(1)), close_when=below(CLOSE, number(100)), close_after=3))
    )
    strategy.position = held

    assert strategy.exit_reason(bars) == expected


def test_a_missing_value_keeps_the_position() -> None:
    late = {"type": "not", "condition": above(CLOSE, {"type": "sma", "days": 50})}
    strategy = RuleStrategy(single(long=side(above(CLOSE, number(1)), close_when=late)))
    strategy.position = PositionView("long", 5, 100, 2)

    assert strategy.exit_reason(RISING) is None


def test_another_symbol_is_read_and_not_traded() -> None:
    other = above(
        {"type": "price", "symbol": "IDX"}, {"type": "sma", "days": 2, "source": {"type": "price", "symbol": "IDX"}}
    )
    strategy = RuleStrategy(single(long=side(other)))
    assert strategy.extra_symbols == ["IDX"]

    for bars, expected in ((RISING, 1), (FALLING, 0)):
        strategy.other_bars = {"IDX": bars}
        assert strategy.generate_signals(FALLING)["signal"] == expected


def test_the_same_definition_and_bars_give_the_same_answer() -> None:
    rules = single(long=side(above(CLOSE, {"type": "ema", "days": 9}), stop={"type": "atr"}, target={"type": "risk"}))
    first, second = RuleStrategy(rules), RuleStrategy(RuleStrategy(rules).parameters)
    bars = walk(300)

    for end in range(200, 300, 9):
        before = bars.iloc[:end].copy()
        assert first.generate_signals(before) == second.generate_signals(before) == first.generate_signals(before)
        pd.testing.assert_frame_equal(before, bars.iloc[:end])


# ── A ranked list ────────────────────────────────────────────────────────────

UNIVERSE = {"AAA": frame([10.0, 10, 11]), "BBB": frame([10.0, 10, 13]), "CCC": frame([10.0, 10, 12])}


def positions(universe: dict[str, pd.DataFrame] = UNIVERSE, **values: Any) -> dict[str, float]:
    return RankedRuleStrategy(ranked(**values)).generate_portfolio(universe).positions


def test_it_holds_the_best() -> None:
    assert positions() == {"BBB": 0.5, "CCC": 0.5}
    assert positions(best="lowest", hold=1, invested=80) == {"AAA": 0.8}


def test_what_does_not_qualify_leaves_cash() -> None:
    assert positions(only_if=above(CLOSE, number(12))) == {"BBB": 0.5}
    assert positions(only_if=above(CLOSE, number(99))) == {}
    assert positions({"AAA": UNIVERSE["AAA"], "BBB": UNIVERSE["BBB"].iloc[-1:]}) == {"AAA": 0.5}


def test_equal_scores_keep_the_order_of_the_list() -> None:
    same = dict.fromkeys(("CCC", "BBB", "AAA"), UNIVERSE["AAA"])

    assert list(positions(same)) == ["AAA", "BBB"]


def test_calm_symbols_get_more() -> None:
    calm = {"type": "inverse_volatility", "days": 5}
    quiet, wild = frame([100.0, 101, 100, 101, 100, 101]), frame([100.0, 102, 100, 102, 100, 102])
    found = positions(
        {"AAA": quiet, "BBB": wild, "CCC": frame([1.0] * 6)}, weights=calm, only_if=above(CLOSE, number(2))
    )

    assert found["AAA"] / found["BBB"] == pytest.approx(2, rel=0.01)
    assert sum(found.values()) == pytest.approx(1)


# ── As the backtest and live trading load them ───────────────────────────────


@pytest.mark.parametrize(("file", "definition"), [("built_single", single()), ("built_ranked", ranked())])
def test_the_files_pass_the_checks_of_every_strategy(file: str, definition: dict[str, Any]) -> None:
    source = Path(f"src/strategy/implementations/{file}.py").read_text(encoding="utf-8")

    result = validate_strategy_source(source, f"{file}.py", definition)
    assert not result.violations
    strategy = build_strategy(load_strategy_source(source, f"{file}.py"), definition)
    assert strategy.name == definition["name"]
    assert build_strategy(type(strategy), strategy.parameters).parameters == strategy.parameters


def test_a_wrong_definition_is_refused() -> None:
    with pytest.raises(ParameterError, match="never trade"):
        build_strategy(RuleStrategy, {"name": "x"})
    with pytest.raises(ValidationError):
        RuleStrategy({"name": "x"})

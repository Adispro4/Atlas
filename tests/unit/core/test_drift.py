"""The arithmetic of the drift check (R73, R94, R103)."""

from __future__ import annotations

import json
from datetime import date, timedelta

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.core.drift import (
    HALF,
    TRADE_SESSIONS,
    Expected,
    Level,
    Limits,
    Standing,
    Step,
    advance,
    expected_closings,
    fall_now,
    limits_of,
    score_with,
    slippage_sign,
    trades_sign,
)
from src.core.resampling import probability_above_zero


START = date(2026, 1, 1)
LIMITS = Limits(look=0.10, act=0.20)


def _day(number: int) -> date:
    return START + timedelta(days=number)


def _days(*returns: float) -> list[tuple[date, float]]:
    return [(_day(number + 1), value) for number, value in enumerate(returns)]


def _walk(
    *falls: float,
    automatic: bool = True,
    signs: bool = False,
    pause_at: float | None = None,
    before: Standing | None = None,
) -> list[Step]:
    """One step for each fall, each going on from the one before."""
    standing, steps = before or Standing(), []
    for fall in falls:
        steps.append(advance(standing, fall, LIMITS, signs=signs, automatic=automatic, pause_at=pause_at))
        standing = steps[-1].standing
    return steps


# ── What a release brings ────────────────────────────────────────────────


@pytest.mark.parametrize("closings", [None, (2, 9)])
def test_what_is_expected_comes_back_from_its_text(closings: tuple[int, int] | None) -> None:
    expected = Expected(returns=[0.01, -0.02, 0.0], closings=closings, slippage_bps=5.0)
    assert Expected.from_json(expected.to_json()) == expected


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("not json", ValueError),
        ("", ValueError),
        ("[]", TypeError),
        ("{}", KeyError),
        ('{"returns": [], "closings": null}', KeyError),
        ('{"returns": ["x"], "closings": null, "slippage_bps": 1}', ValueError),
        ('{"returns": 1, "closings": null, "slippage_bps": 1}', TypeError),
    ],
)
def test_damaged_text_is_not_read(text: str, error: type[Exception]) -> None:
    with pytest.raises(error):
        Expected.from_json(text)


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_a_figure_that_is_no_number_is_not_written(value: float) -> None:
    with pytest.raises(ValueError, match="not JSON compliant"):
        Expected(returns=[value], closings=None, slippage_bps=1.0).to_json()
    assert json.loads(Expected(returns=[0.1], closings=None, slippage_bps=1.0).to_json())


# ── The limits ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fall", "level"),
    [
        (-0.1, Level.AS_EXPECTED),
        (0.0, Level.AS_EXPECTED),
        (0.0999, Level.AS_EXPECTED),
        (0.10, Level.LOOK),
        (0.1999, Level.LOOK),
        (0.20, Level.LOOK_SOON),
        (1.0, Level.LOOK_SOON),
    ],
)
def test_a_limit_counts_from_the_fall_that_reaches_it(fall: float, level: Level) -> None:
    assert LIMITS.level(fall) is level


def test_without_a_fall_nothing_is_reached_even_if_the_limits_are_zero() -> None:
    assert Limits(0.0, 0.0).level(0.0) is Level.AS_EXPECTED


def test_there_are_no_limits_with_less_than_60_days() -> None:
    returns = [float(value) for value in np.random.default_rng(1).normal(0.0, 0.01, 60)]
    assert limits_of(returns[:59], 0.2, 0.01) is None
    limits = limits_of(returns, 0.2, 0.01)
    assert limits is not None
    assert 0 < limits.look < limits.act < 1


# ── The fall ─────────────────────────────────────────────────────────────


def test_the_start_is_a_highest_point() -> None:
    fall = fall_now(START, _days(-0.1))
    assert (fall.now, fall.since) == (pytest.approx(0.1), START)


def test_without_a_day_nothing_has_fallen() -> None:
    fall = fall_now(START, [])
    assert (fall.now, fall.since) == (0.0, START)


def test_several_days_are_strung_together() -> None:
    fall = fall_now(START, _days(0.1, -0.5, 0.2))
    assert (fall.now, fall.since) == (pytest.approx(1 - 0.5 * 1.2), _day(1))


@pytest.mark.parametrize(("age", "fallen"), [(364, 0.2), (365, 0.0), (400, 0.0)])
def test_a_point_older_than_365_days_no_longer_counts(age: int, fallen: float) -> None:
    returns = [(_day(1), -0.2), (_day(age), 0.0)]
    assert fall_now(START, returns).now == pytest.approx(fallen)


@pytest.mark.parametrize("value", [-1.0, -1.5])
def test_a_loss_of_everything_is_a_fall_of_all(value: float) -> None:
    assert fall_now(START, _days(value, 0.5)).now == 1.0


def test_everything_stays_lost_when_no_better_point_is_left() -> None:
    assert fall_now(START, [(_day(1), -1.0), (_day(800), 0.0)]).now == 1.0


@given(st.lists(st.floats(-2.0, 2.0), max_size=500))
def test_a_fall_is_between_nothing_and_all_from_a_day_of_the_last_year(returns: list[float]) -> None:
    fall = fall_now(START, _days(*returns))
    last = _day(len(returns))
    assert 0.0 <= fall.now <= 1.0
    assert last - timedelta(days=365) < fall.since <= last


# ── From one check to the next ───────────────────────────────────────────


def test_each_level_is_told_once_and_the_second_after_the_first() -> None:
    steps = _walk(0.05, 0.12, 0.15, 0.09, 0.12, 0.21, 0.15, 0.25, automatic=False)
    assert [step.prompt for step in steps] == [False, True, False, False, False, True, False, False]
    assert [step.level for step in steps][1] is Level.LOOK
    assert steps[5].level is Level.LOOK_SOON


@pytest.mark.parametrize(
    ("falls", "told_again"),
    [
        ((0.16, 0.09, 0.12), False),  # below the limit, but less than half made up
        ((0.16, 0.081, 0.12), False),
        ((0.16, 0.08, 0.12), True),  # half of the deepest fall is made up
        ((0.16, 0.0, 0.12), True),
    ],
)
def test_it_is_told_again_only_when_half_of_the_fall_is_made_up(falls: tuple[float, ...], told_again: bool) -> None:
    assert _walk(*falls, automatic=False)[-1].prompt is told_again


def test_half_of_a_fall_is_not_enough_above_the_limit() -> None:
    steps = _walk(0.30, 0.12)
    assert steps[-1].level is Level.LOOK
    assert steps[-1].standing.halved, "half of 30% is made up, but 12% is still beyond the first limit"


def test_half_size_begins_at_the_first_limit_and_ends_when_half_is_made_up() -> None:
    steps = _walk(0.09, 0.10, 0.16, 0.09, 0.08, 0.05)
    assert [step.standing.halved for step in steps] == [False, True, True, True, False, False]
    assert not any(step.pause for step in steps)
    assert steps[4].standing == Standing()


@given(st.lists(st.tuples(st.floats(0.0, 1.0), st.booleans()), max_size=30))
def test_with_alert_nothing_is_halved_or_paused(checks: list[tuple[float, bool]]) -> None:
    standing = Standing()
    for fall, signs in checks:
        step = advance(standing, fall, LIMITS, signs=signs, automatic=False, pause_at=0.05)
        standing = step.standing
        assert not step.pause
        assert not standing.halved


@pytest.mark.parametrize(
    ("pause_at", "fall", "paused"),
    [
        (None, 0.1999, False),
        (None, 0.20, True),
        (0.05, 0.0499, False),
        (0.05, 0.05, True),
        (0.50, 0.19, False),  # a later limit of its own does not replace the one of all
        (0.50, 0.20, True),
    ],
)
def test_the_fall_at_which_an_automatic_strategy_pauses(pause_at: float | None, fall: float, paused: bool) -> None:
    (step,) = _walk(fall, pause_at=pause_at)
    assert step.pause is paused
    if paused:
        assert (step.level, step.prompt) == (Level.LOOK_SOON, True)


def test_without_a_fall_it_never_pauses() -> None:
    step = advance(Standing(), 0.0, Limits(0.0, 0.0), signs=False, automatic=True)
    assert not step.pause


def test_a_sign_alone_leads_to_a_look_and_never_to_half_size() -> None:
    steps = _walk(0.0, 0.05, signs=True)
    assert [(step.level, step.prompt, step.pause) for step in steps] == [
        (Level.LOOK, True, False),
        (Level.LOOK, False, False),
    ]
    assert not steps[-1].standing.halved


def test_a_sign_does_not_hide_a_deeper_fall() -> None:
    (step,) = _walk(0.25, signs=True, automatic=False)
    assert step.level is Level.LOOK_SOON


def test_one_told_for_a_sign_is_told_again_after_it_was_as_expected() -> None:
    (sign,) = _walk(0.04, signs=True)
    (quiet,) = _walk(0.04, before=sign.standing)
    assert quiet.standing == Standing(), "it has no fall to make up"
    (again,) = _walk(0.04, signs=True, before=quiet.standing)
    assert again.prompt


def test_a_sign_that_stays_keeps_the_level_told() -> None:
    steps = _walk(0.21, 0.0, automatic=False)
    (with_sign,) = _walk(0.0, signs=True, automatic=False, before=steps[0].standing)
    assert with_sign.standing.told is Level.LOOK_SOON
    assert not with_sign.prompt


@given(
    st.lists(st.tuples(st.floats(0.0, 1.0), st.booleans()), min_size=1, max_size=30),
    st.booleans(),
    st.one_of(st.none(), st.floats(0.01, 0.99)),
)
def test_what_holds_after_any_course(checks: list[tuple[float, bool]], automatic: bool, pause_at: float | None) -> None:
    standing = Standing()
    for fall, signs in checks:
        before = standing
        step = advance(standing, fall, LIMITS, signs=signs, automatic=automatic, pause_at=pause_at)
        standing = step.standing
        assert step.prompt == (step.level > before.told)
        assert step.level >= LIMITS.level(fall)
        assert step.level >= Level.LOOK or not signs
        if standing != Standing():
            assert standing.told >= step.level
        if automatic and fall >= LIMITS.act:
            assert step.pause
            assert standing.halved
        if standing.halved and not before.halved:
            assert fall >= LIMITS.look
        if before.halved and not standing.halved:
            assert fall < LIMITS.look
            assert fall <= max(before.deepest, fall) * HALF or before.deepest < LIMITS.look


# ── Other signs ──────────────────────────────────────────────────────────


def test_closings_are_counted_in_every_63_sessions_in_a_row() -> None:
    days = [_day(number) for number in range(2 * TRADE_SESSIONS)]
    closings = {days[0]: 5, days[70]: 2, _day(999): 100}
    assert expected_closings(days, closings) == (0, 5)
    assert expected_closings(days, dict.fromkeys(days, 1)) == (TRADE_SESSIONS, TRADE_SESSIONS)


def test_there_is_no_range_with_less_than_two_periods() -> None:
    days = [_day(number) for number in range(2 * TRADE_SESSIONS - 1)]
    assert expected_closings(days, {days[0]: 1}) is None


@pytest.mark.parametrize(("closings", "expected"), [(2, (2, 5)), (5, (2, 5)), (0, (0, 0)), (99, None)])
def test_closings_within_the_range_are_no_sign(closings: int, expected: tuple[int, int] | None) -> None:
    assert trades_sign(closings, expected) is None


@pytest.mark.parametrize(
    ("closings", "expected", "words"),
    [
        (0, (2, 5), "not once in 63 sessions, its backtest between 2 and 5 times"),
        (1, (2, 5), "once in 63 sessions, its backtest between 2 and 5 times"),
        (6, (2, 5), "6 times in 63 sessions, its backtest between 2 and 5 times"),
        (6, (4, 4), "6 times in 63 sessions, its backtest 4 times"),
    ],
)
def test_too_few_or_too_many_closings_are_said(closings: int, expected: tuple[int, int], words: str) -> None:
    assert trades_sign(closings, expected) == f"it closed positions {words}"


@pytest.mark.parametrize(("orders", "sign"), [(19, False), (20, True)])
def test_slippage_is_judged_from_20_orders_on(orders: int, sign: bool) -> None:
    assert (slippage_sign([(15.0, 5.0)] * orders) is not None) is sign


def test_the_sign_names_both_costs() -> None:
    assert slippage_sign([(15.0, 5.0)] * 20) == (
        "its last 20 orders cost 0.15% of slippage on average, and the backtest assumes 0.05%"
    )


@pytest.mark.parametrize(
    "costs",
    [
        [(5.0, 5.0)] * 40,
        [(1.0, 5.0)] * 40,
        [(206.0, 5.0), (-194.0, 5.0)] * 20,  # 1 point dearer on average, within chance
    ],
    ids=["as assumed", "cheaper", "noisy"],
)
def test_no_slippage_sign(costs: list[tuple[float, float]]) -> None:
    assert slippage_sign(costs) is None


def test_the_score_is_that_of_all_days_together() -> None:
    unseen = [float(value) for value in np.random.default_rng(2).normal(0.001, 0.01, 30)]
    traded = [-0.02, 0.01]
    assert score_with(unseen, traded) == probability_above_zero(np.array(unseen + traded))
    assert score_with(unseen, traded) != score_with(unseen, [])
    assert score_with(unseen[:10], []) is None

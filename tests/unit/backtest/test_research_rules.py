"""The rules of research: what is kept aside, what a search may choose, and the confidence score."""

from __future__ import annotations

import math
from datetime import date, timedelta
from itertools import pairwise

import numpy as np
import pytest
from scipy import stats

from src.backtest.research_rules import (
    Outcome,
    choose,
    confidence,
    judge,
    walk_forward_windows,
)
from src.core.research_store import first_unseen_day


def days(count: int) -> list[date]:
    return [date(2020, 1, 1) + timedelta(days=number) for number in range(count)]


@pytest.mark.parametrize(("count", "first"), [(10, 7), (11, 8), (100, 70), (101, 71), (4, 3)])
def test_the_last_part_of_the_sessions_is_unseen(count: int, first: int) -> None:
    assert first_unseen_day(days(count), 0.3) == days(count)[first]


def test_a_share_that_a_float_cannot_hold_keeps_the_day_aside() -> None:
    assert first_unseen_day(days(10), 0.7) == days(10)[3]  # 10 * (1 - 0.7) is 3.0000000000000004


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_too_few_sessions_keep_nothing_aside(count: int) -> None:
    with pytest.raises(ValueError, match="too few"):
        first_unseen_day(days(count), 0.3)


@pytest.mark.parametrize("fixed_start", [False, True])
def test_the_test_windows_follow_each_other_up_to_the_last_session(fixed_start: bool) -> None:
    sessions = days(170)  # 8 windows of 21, and 2 sessions left over

    windows = walk_forward_windows(sessions, 5, 3, fixed_start=fixed_start)

    place = sessions.index
    assert windows[-1].test_to == sessions[-1]
    assert [place(item.test_to) - place(item.test_from) + 1 for item in windows] == [21] * 5
    for item, after in pairwise(windows):
        assert place(after.test_from) == place(item.test_to) + 1
    assert all(place(item.tune_to) + 1 == place(item.test_from) for item in windows)
    assert windows[0].tune_from == sessions[0]
    lengths = [place(item.tune_to) - place(item.tune_from) + 1 for item in windows]
    assert lengths == ([65, 86, 107, 128, 149] if fixed_start else [65, 63, 63, 63, 63])


def test_windows_need_twenty_sessions_each() -> None:
    assert len(walk_forward_windows(days(160), 5, 3)) == 5
    with pytest.raises(ValueError, match="159 sessions are too few"):
        walk_forward_windows(days(159), 5, 3)


def line(*sharpes: float, returns: float = 0.1) -> dict[tuple[int, ...], Outcome]:
    return {(number,): Outcome(value, returns if value >= 0 else -0.1) for number, value in enumerate(sharpes)}


def test_a_broad_hill_is_chosen_in_its_middle() -> None:
    choice = choose([5], line(0.5, 1.0, 1.2, 1.0, 0.4), 0.6)

    assert choice.setting == (2,)
    assert choice.neighbourhood == pytest.approx((1.0 + 1.2 + 1.0) / 3)
    assert choice.neighbours == pytest.approx(1.0)
    assert (choice.flags, choice.at_edge) == ((), ())


def test_a_lone_peak_is_flagged() -> None:
    choice = choose([5], line(0.0, 0.0, 3.0, 0.0, 0.0), 0.6)

    assert choice.setting == (2,)
    assert choice.neighbours == 0
    assert "less than 60% of the best result of 3.00" in choice.flags[0]


def test_a_lone_peak_of_two_ranges_is_flagged() -> None:
    outcomes = {(a, b): Outcome(3.0 if (a, b) == (1, 1) else 0.1, 0.1) for a in range(3) for b in range(3)}

    choice = choose([3, 3], outcomes, 0.6)

    assert choice.setting == (0, 1)  # beside the peak, and first of four that are alike
    assert choice.flags
    assert judge([3, 3], outcomes, (1, 1), 0.6).flags
    assert choice.at_edge == (0,)


def test_on_a_tie_the_lower_values_win() -> None:
    assert choose([3], line(1.0, 1.0, 1.0), 0.6).setting == (0,)


def test_on_a_tie_of_neighbourhoods_the_better_one_wins() -> None:
    assert choose([3], line(1.0, 3.0, 2.0), 0.6).setting == (2,)  # 2.5 against 2.0 and 2.0


def test_a_setting_without_neighbours_is_flagged() -> None:
    outcomes = {(0,): Outcome(1.0, 0.1), (2,): Outcome(2.0, 0.1)}

    choice = choose([3], outcomes, 0.6)

    assert (choice.setting, choice.neighbours, choice.neighbourhood) == ((2,), None, 2.0)
    assert "no neighbour could be tested" in choice.flags


def test_a_setting_that_only_sits_beside_a_peak_is_flagged() -> None:
    choice = choose([3], line(0.0, 3.0, 0.0), 0.6)

    assert choice.setting == (0,)  # its only neighbour is the peak, so its neighbourhood is the best one
    assert choice.flags == ("its own Sharpe ratio of 0.00 is less than 60% of the best result of 3.00",)


def test_the_best_at_the_end_of_a_range_is_said() -> None:
    choice = choose([3], line(1.0, 2.0, 3.0), 0.6)

    assert (choice.setting, choice.at_edge) == ((2,), (0,))


def test_nothing_that_earns_is_flagged() -> None:
    choice = choose([3], line(-1.0, -0.5, -2.0), 0.6)

    assert "no setting has a Sharpe ratio above 0" in choice.flags
    assert "it loses money itself" in choice.flags


def test_a_neighbour_that_loses_is_flagged() -> None:
    outcomes = {(0,): Outcome(1.0, -0.01), (1,): Outcome(1.2, 0.1), (2,): Outcome(1.1, 0.1)}

    assert "1 of its 2 neighbours loses money" in judge([3], outcomes, (1,), 0.6).flags


def test_nothing_possible_and_nothing_tried_are_errors() -> None:
    with pytest.raises(ValueError, match="none of the settings"):
        choose([3], {}, 0.6)
    with pytest.raises(KeyError):
        judge([3], line(1.0), (1,), 0.6)


# A few large falls among many small gains: skewed to the left, with fat tails.
RETURNS = [0.004, -0.002, 0.003, 0.001, -0.001] * 20 + [-0.05, -0.03, 0.02]


def by_hand(returns: list[float]) -> float:
    values = np.array(returns)
    sharpe = values.mean() / values.std(ddof=1)
    skew = stats.skew(values)
    kurtosis = stats.kurtosis(values, fisher=False)
    spread = math.sqrt(1 - skew * sharpe + (kurtosis - 1) / 4 * sharpe**2)
    return float(stats.norm.cdf(sharpe * math.sqrt(len(values) - 1) / spread))


def test_the_score_is_the_probabilistic_sharpe_ratio() -> None:
    assert stats.skew(RETURNS) < -1
    assert stats.kurtosis(RETURNS) > 3

    judged = confidence(RETURNS, 40, 1, least_score=0.95, least_trades=30)

    assert judged.score == pytest.approx(by_hand(RETURNS), rel=1e-12)
    assert 0.5 < judged.score < 1  # type: ignore[operator]


@pytest.mark.parametrize(("versions", "mark"), [(0, 0.95), (1, 0.95), (10, 0.995)])
def test_more_versions_raise_the_mark(versions: int, mark: float) -> None:
    assert confidence(RETURNS, 40, versions, least_score=0.95, least_trades=30).mark == pytest.approx(mark)


def test_it_passes_with_enough_trades_and_a_high_score_only() -> None:
    good = [0.004, 0.001, -0.001] * 40

    assert confidence(good, 30, 1, least_score=0.95, least_trades=30).passed
    assert not confidence(good, 29, 1, least_score=0.95, least_trades=30).passed
    assert not confidence(RETURNS, 30, 10, least_score=0.95, least_trades=30).passed


@pytest.mark.parametrize(
    "returns", [[0.0] * 50, [0.001] * 50, [0.001, -0.001] * 9, [float("nan"), *[0.001, -0.001] * 20]]
)
def test_returns_that_say_nothing_have_no_score(returns: list[float]) -> None:
    judged = confidence(returns, 100, 1, least_score=0.95, least_trades=30)

    assert (judged.score, judged.passed) == (None, False)

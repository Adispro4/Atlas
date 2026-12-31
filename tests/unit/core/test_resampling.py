"""What a strategy is likely to do in a year, drawn from its own days."""

from __future__ import annotations

import numpy as np
import pytest

from src.core.resampling import LEAST_DAYS, likely_year


def test_days_that_never_change_have_one_possible_year() -> None:
    year = likely_year([0.001] * 300)

    assert year is not None
    assert year.return_at(0.05) == pytest.approx(1.001**252 - 1)
    assert year.return_at(0.95) == pytest.approx(1.001**252 - 1)
    assert year.falls.max() == 0
    assert (year.chance_of_loss, year.chance_of_fall(0.01)) == (0, 0)


def test_a_fall_on_the_first_days_of_a_year_counts() -> None:
    year = likely_year([-0.001] * 300)

    assert year is not None
    assert year.fall_reached_by(0.2) == pytest.approx(1 - 0.999**252)
    assert year.chance_of_loss == 1


def test_bad_days_in_a_row_stay_together() -> None:
    """One bad month in ten. Drawn day by day, a year would never lose 15% at once."""
    days = ([0.0] * 180 + [-0.01] * 20) * 5
    year = likely_year(days)

    assert year is not None
    assert year.chance_of_fall(0.15) > 0.5
    assert year.chance_of_fall(0.9) == 0


def test_it_agrees_with_the_figures_that_the_plan_was_made_with() -> None:
    """Sharpe 1 and a volatility of 10% (docs/specs/dashboard/recommendations.md): 20 of 100 years fall by 11%."""
    random = np.random.default_rng(7)
    days = random.standard_normal(20_000)
    days = 0.1 / 252**0.5 * (days - days.mean()) / days.std() + 0.1 / 252
    year = likely_year(days.tolist())

    assert year is not None
    assert year.fall_reached_by(0.2) == pytest.approx(0.105, abs=0.012)
    assert year.fall_reached_by(0.01) == pytest.approx(0.185, abs=0.025)
    assert year.chance_of_loss == pytest.approx(0.16, abs=0.03)


def test_the_same_days_give_the_same_answer() -> None:
    days = np.random.default_rng(1).normal(0, 0.01, 100).tolist()
    first, second = likely_year(days), likely_year(days)

    assert first is not None
    assert second is not None
    assert np.array_equal(first.falls, second.falls)
    assert np.array_equal(first.returns, second.returns)


def test_too_few_days_say_nothing() -> None:
    assert likely_year([0.001] * (LEAST_DAYS - 1)) is None
    assert likely_year([0.001] * LEAST_DAYS) is not None


@pytest.mark.parametrize("wrong", [float("nan"), float("inf"), -1.01])
def test_returns_that_cannot_be_are_refused(wrong: float) -> None:
    with pytest.raises(ValueError, match="must be a number of at least -1"):
        likely_year([0.001] * 100 + [wrong])


def test_losing_everything_is_a_fall_of_all() -> None:
    year = likely_year([0.0] * 99 + [-1.0])

    assert year is not None
    assert year.falls[-1] == 1
    assert year.returns[0] == -1

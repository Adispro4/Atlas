"""What a strategy is likely to do in a year, drawn from its own days."""

from __future__ import annotations

import numpy as np
import pytest

from src.core.resampling import LEAST_DAYS, likely_figures, likely_range, likely_year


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


# ── The range by session, and the figures of shorter periods (R51, R102) ─────


def _some_days() -> list[float]:
    return np.random.default_rng(1).normal(0.0003, 0.01, 150).tolist()


def test_the_year_is_still_drawn_as_before_the_range_was_added() -> None:
    """Fixed numbers from before ``likely_range()`` shared the draws."""
    year = likely_year(_some_days())

    assert year is not None
    assert [year.return_at(share) for share in (0.05, 0.5, 0.95)] == pytest.approx(
        [-0.22104323931208106, -0.13037863312159215, -0.027280889225298942], rel=1e-12
    )
    assert year.fall_reached_by(0.2) == pytest.approx(0.20715481559062776, rel=1e-12)
    assert year.fall_reached_by(0.01) == pytest.approx(0.28026949063307083, rel=1e-12)
    assert year.chance_of_loss == 0.9812
    assert float(year.returns.sum()) == pytest.approx(-1279.8784183107505, rel=1e-12)
    assert float(year.falls.sum()) == pytest.approx(1675.4258505498951, rel=1e-12)


def test_the_range_ends_a_year_where_the_year_does() -> None:
    year = likely_year(_some_days())
    drawn = likely_range(_some_days(), 252)

    assert year is not None
    assert drawn is not None
    assert len(drawn.low) == 252
    assert [drawn.low[-1], drawn.middle[-1], drawn.high[-1]] == [year.return_at(share) for share in (0.05, 0.5, 0.95)]
    assert np.all(drawn.low <= drawn.middle)
    assert np.all(drawn.middle <= drawn.high)


def test_a_shorter_range_is_the_beginning_of_that_of_a_year() -> None:
    short, year = likely_range(_some_days(), 30), likely_range(_some_days(), 252)

    assert short is not None
    assert year is not None
    assert np.array_equal(short.low, year.low[:30])


def test_days_that_never_change_have_a_range_without_width() -> None:
    drawn = likely_range([0.001] * 100, 300)

    assert drawn is not None
    assert len(drawn.middle) == 300
    assert drawn.low[0] == pytest.approx(0.001)
    assert drawn.low[-1] == pytest.approx(1.001**300 - 1)
    assert drawn.high[-1] == pytest.approx(1.001**300 - 1)


def test_figures_of_periods_without_any_change() -> None:
    figures = likely_figures([0.001] * 100, 20)

    assert figures is not None
    assert figures.yearly_return == pytest.approx((1.001**252 - 1, 1.001**252 - 1))
    assert figures.largest_fall == (0, 0)
    assert figures.sharpe is None


def test_figures_of_periods_with_losses() -> None:
    figures = likely_figures([-0.001] * 100, 40)

    assert figures is not None
    assert figures.largest_fall == pytest.approx((1 - 0.999**40, 1 - 0.999**40))


def test_longer_periods_fall_further_and_their_yearly_return_varies_less() -> None:
    short, long = likely_figures(_some_days(), 20), likely_figures(_some_days(), 252)

    assert short is not None
    assert long is not None
    assert long.largest_fall[1] > short.largest_fall[1]
    assert long.yearly_return[1] - long.yearly_return[0] < short.yearly_return[1] - short.yearly_return[0]
    assert short.sharpe is not None
    assert short.sharpe[0] < 0 < short.sharpe[1]


def test_range_and_figures_need_days_and_sessions() -> None:
    assert likely_range([0.001] * (LEAST_DAYS - 1), 10) is None
    assert likely_figures([0.001] * (LEAST_DAYS - 1), 10) is None
    with pytest.raises(ValueError, match="at least one session"):
        likely_range([0.001] * 100, 0)
    with pytest.raises(ValueError, match="at least two sessions"):
        likely_figures([0.001] * 100, 1)
    with pytest.raises(ValueError, match="must be a number"):
        likely_range([float("nan")] * 100, 5)

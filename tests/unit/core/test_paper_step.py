"""How many trades paper needs (R93), and that its settings are no part of a release."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from src.core.config import SystemConfig
from src.core.paper_step import PaperRules, progress, trades_needed
from src.core.releases import trade_settings


RULES = PaperRules(30, 3, 6, 3, 30)
# Exactly four years of average months, so that trades a year are a quarter of all trades.
FIRST, LAST = date(2015, 1, 1), date(2018, 12, 31)


@pytest.mark.parametrize(
    ("a_year", "slow", "needed"),
    [(12, False, 3), (40, False, 10), (80, False, 20), (6, True, 3), (25, True, 13), (1, False, 3), (900, False, 30)],
)
def test_the_numbers_of_typical_strategies(a_year: int, slow: bool, needed: int) -> None:
    assert trades_needed(a_year * 4, FIRST, LAST, slow=slow, rules=RULES) == needed


def done(**values: Any) -> Any:
    given: dict[str, Any] = {
        "needed": 3,
        "backtest_trades": 48,
        "first_day": FIRST,
        "last_day": LAST,
        "days": 30,
        "trades": 3,
        "open_differences": 0,
        "today": date(2026, 3, 6),
    }
    return progress(RULES, **(given | values))


def test_complete_needs_both_numbers_and_no_open_difference() -> None:
    assert done().complete
    assert not done(days=29).complete
    assert not done(trades=2).complete
    assert not done(open_differences=1).complete


def test_the_likely_date_counts_weekdays_and_the_rate_of_the_backtest() -> None:
    # Two more trading days from a Friday.
    assert done(days=28).likely == date(2026, 3, 10)
    # One trade a month: two are missing, which takes longer than the days.
    assert done(days=28, trades=1).likely > date(2026, 4, 30)


def test_there_is_no_likely_date_without_trades_in_the_backtest() -> None:
    assert done(backtest_trades=0, trades=0).likely is None


def test_the_settings_are_no_part_of_a_release() -> None:
    changed = SystemConfig.model_validate(
        {"promotion": {"paper_trading_days": 90, "paper_months": 12, "paper_most_trades": 99}}
    )
    plain = SystemConfig()

    for kind, schedule in (("single", "daily"), ("universe", "weekly")):
        given = {"kind": kind, "schedule": schedule, "symbols": ["KO"]}
        assert trade_settings(changed, **given) == trade_settings(plain, **given)


@pytest.mark.parametrize(
    "promotion",
    [
        {"paper_trading_days": 0},
        {"paper_months": 0},
        {"paper_months": 121},
        {"paper_least_trades": 31},
    ],
)
def test_bounds_of_the_settings(promotion: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        SystemConfig.model_validate({"promotion": promotion})

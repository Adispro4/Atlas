"""Which daily bars are reported before a strategy sees them, and which it may see."""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import pytest

from src.core.bar_checks import AcceptedJumps, BarChecker, bars_hash, describe, scale_change, usable_bars
from src.core.config import DataConfig
from src.core.order_rules import new_sessions


DAYS = [stamp.date() for stamp in pd.bdate_range("2026-11-02", periods=6)]
NAN = float("nan")
Row = tuple[float, float, float, float, float]
FLAT: Row = (100, 101, 99, 100, 1000)


def _frame(*rows: Row | None, **columns: Any) -> pd.DataFrame:
    """Bars of ``DAYS``. ``None`` leaves a day out."""
    index = pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day, row in zip(DAYS, rows, strict=False) if row])
    names = ["open", "high", "low", "close", "volume"]
    return pd.DataFrame([row for row in rows if row], columns=names, index=index).assign(**columns)


def _found(bars: pd.DataFrame, accepted: AcceptedJumps = (), **settings: Any) -> list[tuple[date, str]]:
    findings = BarChecker(DataConfig(**settings), lambda: accepted).findings("X", bars, DAYS)
    return [(finding.day, finding.kind) for finding in findings]


def test_good_bars_have_no_findings() -> None:
    assert _found(_frame(*[FLAT] * 6)) == []


@pytest.mark.parametrize(
    "row",
    [
        (100, 98, 99, 100, 1000),  # high below low
        (103, 101, 99, 100, 1000),
        (100, 101, 99, 98, 1000),
        (100, 101, 0, 100, 1000),
        (100, 101, 99, NAN, 1000),
        (100, float("inf"), 99, 100, 1000),
        (100, 101, 99, 100, -1),
    ],
)
def test_impossible_bars_are_reported_and_left_out(row: Row) -> None:
    bars = _frame(FLAT, FLAT, row, FLAT, FLAT, FLAT)
    assert _found(bars) == [(DAYS[2], "impossible")]
    assert len(usable_bars(bars)) == 5


def test_a_close_that_rounding_put_outside_the_range_is_fine() -> None:
    bars = _frame(FLAT, (100, 101, 99.01, 99, 0), *[FLAT] * 4)
    assert _found(bars) == []
    assert len(usable_bars(bars)) == 6


def test_gaps_and_placeholders_are_missing() -> None:
    assert _found(_frame(FLAT, None, FLAT, FLAT, FLAT, FLAT)) == [(DAYS[1], "missing")]
    filled = _frame(*[FLAT] * 6, synthetic=[False, True, None, False, False, False])
    assert _found(filled) == [(DAYS[1], "missing")]
    assert len(usable_bars(filled)) == 5
    assert not usable_bars(filled)["synthetic"].any()


def test_only_the_first_session_before_and_after_the_life_of_a_symbol() -> None:
    assert _found(_frame(None, None, FLAT, FLAT, None, None)) == [(DAYS[4], "missing")]


@pytest.mark.parametrize(
    ("row", "found"),
    [
        ((100, 125, 100, 120, 1), False),
        ((100, 126, 100, 120, 1), True),
        ((100, 100, 75, 80, 1), False),
        ((100, 100, 74, 80, 1), True),
    ],
)
def test_a_move_beyond_the_limit_is_a_jump(row: Row, found: bool) -> None:
    bars = _frame(FLAT, FLAT, row)
    assert _found(bars)[:1] == ([(DAYS[2], "jump")] if found else [(DAYS[3], "missing")])


def test_limits_and_marks_belong_to_a_symbol() -> None:
    bars = _frame(FLAT, FLAT, FLAT, FLAT, FLAT, (50, 51, 49, 50, 1))
    assert _found(bars) == [(DAYS[5], "jump")]
    assert _found(bars, [("X", DAYS[5])]) == []
    assert _found(bars, [("Y", DAYS[5]), ("X", DAYS[4])]) == [(DAYS[5], "jump")]
    assert _found(bars, max_daily_move_pct_by_symbol={"X": 60.0}) == []
    assert _found(bars, max_daily_move_pct_by_symbol={"Y": 60.0}) == [(DAYS[5], "jump")]


def test_only_the_sessions_asked_for_count_and_marks_are_read_only_if_needed() -> None:
    def never() -> AcceptedJumps:
        raise AssertionError

    bars = _frame(FLAT, FLAT, (50, 51, 49, 50, 1), (50, 51, 49, 50, 1), None, (50, 51, 49, 50, 1))
    checker = BarChecker(DataConfig(), never)
    assert checker.findings("X", bars, [DAYS[3]]) == []
    findings = checker.findings("X", bars, [DAYS[4], DAYS[3]])
    assert describe(findings) == f"daily bars to check: X has no bar of {DAYS[4]}"
    assert checker.findings("X", bars.iloc[:0], DAYS) == []


@pytest.mark.parametrize(
    ("closes", "expected"),
    [
        ([100, 102, 104, 106], None),
        ([50, 51, 52, 53], 0.5),
        ([1000, 1020, 1040, 1060], 10.0),
        ([50, 51, 104, 106], None),  # only some days differ, so it is not a split
        ([100, 102, 104, 90], None),  # one correction
        ([100.5, 102.5, 104.5, 106.5], None),
    ],
)
def test_scale_change(closes: list[float], expected: float | None) -> None:
    stored = _frame(*[(c, c, c, c, 1.0) for c in (100, 102, 104, 106)])
    received = _frame(*[(c, c, c, c, 1.0) for c in closes])
    assert scale_change(stored, received) == (None if expected is None else pytest.approx(expected))


def test_scale_change_needs_several_common_days() -> None:
    assert scale_change(_frame(FLAT, FLAT), _frame((50, 51, 49, 50, 1), (50, 51, 49, 50, 1), FLAT)) is None


def test_new_sessions_of_a_week_that_began_with_a_holiday() -> None:
    """A Wednesday strategy that ran on Thursday 5 November has seen the bars up to Wednesday the 4th."""
    past = [stamp.date() for stamp in pd.bdate_range("2026-10-26", "2026-11-10") if stamp.date() != date(2026, 11, 4)]
    new = new_sessions("weekly", date(2026, 11, 11), weekly_day=2, past_sessions=past)
    assert new == [date(2026, 11, day) for day in (5, 6, 9, 10)]
    assert new_sessions("daily", date(2026, 11, 11), weekly_day=2, past_sessions=[]) == []


def test_the_hash_of_bars_ignores_a_mark_that_marks_nothing() -> None:
    """A morning run adds the column to a history without it, and backtests on the old days stay repeatable."""
    bars = _frame(FLAT, FLAT)
    grown = pd.concat([bars, _frame(FLAT, FLAT, FLAT, synthetic=False).iloc[2:]])
    assert bars_hash(grown.iloc[:2]) == bars_hash(bars) == bars_hash(bars.assign(synthetic=False))
    assert bars_hash(bars.assign(synthetic=[False, True])) != bars_hash(bars)
    assert bars_hash(bars.assign(synthetic=[None, True])) == bars_hash(bars.assign(synthetic=[False, True]))
    assert bars_hash(bars.assign(volume=1.0)) != bars_hash(bars)

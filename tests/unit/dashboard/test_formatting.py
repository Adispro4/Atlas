"""Times, ages, amounts and account numbers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from src.dashboard.formatting import age_in_words, day_names, file_size, local_time, mask_account, money, percent


_LONDON = ZoneInfo("Europe/London")
_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("moment", "shown", "exchange"),
    [
        # New York changes its clocks before London does, so the difference is 4 hours for some weeks.
        ("2026-03-02T14:30:00+00:00", "2 Mar 2026, 14:30", "2 Mar 2026, 09:30 EST"),
        ("2026-03-20T13:30:00+00:00", "20 Mar 2026, 13:30", "20 Mar 2026, 09:30 EDT"),
        ("2026-04-01T13:30:00+00:00", "1 Apr 2026, 14:30", "1 Apr 2026, 09:30 EDT"),
        ("2026-06-01T02:00:00+02:00", "1 Jun 2026, 01:00", "31 May 2026, 20:00 EDT"),
    ],
)
def test_times_in_the_zone_of_the_operator_and_of_the_exchange(moment: str, shown: str, exchange: str) -> None:
    html = str(local_time(moment, _LONDON))

    assert f">{shown}</time>" in html
    assert f'title="New York: {exchange}"' in html
    assert html == str(local_time(datetime.fromisoformat(moment), _LONDON))


def test_times_without_zone_or_value() -> None:
    assert local_time(None, _LONDON) == "\u2013"
    with pytest.raises(ValueError, match="time zone"):
        local_time("2026-03-02T14:30:00", _LONDON)
    with pytest.raises(ValueError, match="Invalid isoformat"):
        local_time("<b>", _LONDON)


@pytest.mark.parametrize(
    ("ago", "words"),
    [
        (timedelta(0), "just now"),
        (timedelta(seconds=59), "just now"),
        (timedelta(seconds=60), "1 minute ago"),
        (timedelta(minutes=59, seconds=59), "59 minutes ago"),
        (timedelta(hours=1), "1 hour ago"),
        (timedelta(hours=47), "1 day ago"),
        (timedelta(days=400), "400 days ago"),
        (timedelta(seconds=-30), "just now"),
        (timedelta(minutes=-5), "in the future"),
    ],
)
def test_ages(ago: timedelta, words: str) -> None:
    assert age_in_words(_NOW - ago, _NOW) == words


def test_age_of_nothing() -> None:
    assert age_in_words(None) == "\u2013"


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (Decimal("1234567.5"), "1,234,567.50"),
        (2.675, "2.68"),
        (-1234.5, "\u22121,234.50"),
        (Decimal("-0.001"), "0.00"),
        (-0.0, "0.00"),
        (Decimal("-0.005"), "\u22120.01"),
        (0, "0.00"),
    ],
)
def test_money(value: Decimal | float | int, shown: str) -> None:
    assert money(value, "GBP") == f"GBP\u00a0{shown}"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), Decimal("NaN")])
def test_money_that_is_not_a_number(value: Decimal | float) -> None:
    with pytest.raises(ValueError, match="not a number"):
        money(value, "USD")


def test_no_money_and_no_percentage() -> None:
    assert money(None, "USD") == "\u2013"
    assert percent(None) == "\u2013"


@pytest.mark.parametrize(
    ("value", "shown"), [(0.0123, "1.23%"), (-0.5, "\u221250.00%"), (-0.000001, "0.00%"), (Decimal("12"), "1,200.00%")]
)
def test_percentages(value: Decimal | float, shown: str) -> None:
    assert percent(value) == shown


@pytest.mark.parametrize(
    ("account", "shown"),
    [
        ("DU1234567", "DU\u2026567"),
        ("U7654321", "U\u2026321"),
        ("123456", "\u2026456"),
        ("DU123", "\u2026"),
        ("", "\u2026"),
        (None, "\u2013"),
    ],
)
def test_account_numbers_are_never_whole(account: str | None, shown: str) -> None:
    assert mask_account(account) == shown


@pytest.mark.parametrize(
    ("size", "shown"),
    [
        (None, "\u2013"),
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 kB"),
        (5 * 1024**2, "5.0 MB"),
        (3 * 1024**3, "3.0 GB"),
    ],
)
def test_file_sizes(size: int | None, shown: str) -> None:
    assert file_size(size) == shown


def test_days_in_a_sentence_are_written_out() -> None:
    assert day_names("ends on 2023-12-28: from 2023-12-29 on") == "ends on 28 Dec 2023: from 29 Dec 2023 on"
    assert day_names("run 12023-12-281, 2023-13-41 and 5") == "run 12023-12-281, 2023-13-41 and 5"

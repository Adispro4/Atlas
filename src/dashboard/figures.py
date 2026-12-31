"""The words of the figures of trading, and the lines of its curves."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from src.core import performance
from src.dashboard.backtest_shared import day_words
from src.dashboard.formatting import MINUS, NONE, money, percent
from src.dashboard.performance import measures, today


if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import date

    from src.dashboard.performance import Series


__all__: list[str] = [
    "NOT_ENOUGH",
    "curve_line",
    "fall_words",
    "missing_words",
    "sharpe_words",
    "signed_money",
    "signed_share",
    "strategy_figures",
    "when",
]

NOT_ENOUGH = "Not enough days"


def signed_money(value: Decimal | None, currency: str) -> str:
    """An amount that says with its sign whether it is a gain or a loss."""
    if value is None:
        return NONE
    text = money(value, currency)
    # Below half a penny it shows as zero, which is no gain.
    return text.replace("\u00a0", "\u00a0+", 1) if value >= Decimal("0.005") else text


def signed_share(value: float | None) -> str:
    """A share of one as a percentage with the sign of a gain."""
    if value is None:
        return NONE
    text = percent(value)
    return f"+{text}" if value > 0 and text != "0.00%" else text


def fall_words(value: float | None) -> str:
    """How far below the highest value, as a percentage."""
    return NONE if value is None else percent(value)


def sharpe_words(value: float | None) -> str:
    if value is None:
        return NOT_ENOUGH
    text = f"{abs(value):.2f}"
    return f"{MINUS}{text}" if value < 0 and text != "0.00" else text


def when(day: date) -> str:
    """ "today", or the day."""
    return "today" if day == today() else f"on {day_words(day)}"


def missing_words(missing: int) -> str | None:
    """Said under the figures that are worked out from the daily returns."""
    if not missing:
        return None
    days = "1 weekday has" if missing == 1 else f"{missing} weekdays have"
    return f"{days} no record, holidays included. The next record then covers them as well."


def curve_line(name: str, days: Sequence[date], series: Series | None) -> dict[str, object]:
    """One line of the equity chart over *days*, in the shape of the curves of a backtest.

    Return and drawdown are in percent. A day without a row of its own is ``None``.
    """
    found: dict[date, tuple[float | None, float | None, float]] = {}
    if series is not None:
        curve = performance.strung_curve(series.returns())
        falls = performance.falls_of(curve)
        for row, value, fall in zip(series.rows, curve, falls, strict=True):
            found[row.day] = (
                None if value is None else round((value - 1) * 100, 6),
                None if fall is None else round(fall * 100, 6),
                round(float(row.profit), 2),
            )
    values = [found.get(day) for day in days]
    return {
        "name": name,
        "return": [None if value is None else value[0] for value in values],
        "drawdown": [None if value is None else value[1] for value in values],
        "profit": [None if value is None else value[2] for value in values],
    }


def strategy_figures(series: Series | None, currency: str) -> list[tuple[str, str, str | None]]:
    """Label, value and note of the figures of one strategy, as of its newest record."""
    if series is None:
        return []
    found = measures(series)
    day = money(series.newest.exposure, currency)
    capital = series.newest.capital
    share = None if capital is None or capital <= 0 else f"{percent(series.newest.exposure / capital)} of its capital"
    since = signed_money(found.profit_total, currency)
    if found.return_total is not None:
        since = f"{since} ({signed_share(found.return_total)})"
    today_words = signed_money(found.profit_day, currency)
    if found.return_day is not None:
        today_words = f"{today_words} ({signed_share(found.return_day)})"
    note = None if found.return_total is not None else "No capital was recorded, so there is no return"
    return [
        (f"Profit {when(found.day)}", today_words, None),
        ("Profit since the start", since, note),
        (
            "Sharpe ratio",
            sharpe_words(found.sharpe_recent),
            f"Last 60 days. Since the start: {sharpe_words(found.sharpe_all)}",
        ),
        ("Drawdown", fall_words(found.drawdown), "Below the highest value so far"),
        ("In positions", day, share),
    ]

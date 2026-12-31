"""The sessions of the stock markets."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from src.core.errors import StrategyBacktestError


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.core.markets import Market


__all__: list[str] = ["all_days", "sessions_of"]

_PADDING = timedelta(days=14)
"""The calendar only answers for dates well inside the range that it was built for."""


def sessions_of(market: Market, start: date, end: date) -> list[date]:
    """All days from *start* to *end*, both included, on which *market* was open."""
    try:
        import exchange_calendars  # type: ignore[import-untyped]
    except ImportError as exc:
        msg = "The exchange calendar is not installed. Run `uv sync --extra dev --extra research`."
        raise StrategyBacktestError(msg) from exc
    if start > end:
        return []
    calendar = exchange_calendars.get_calendar(market.exchange_calendar, start=start - _PADDING, end=end + _PADDING)
    return [stamp.date() for stamp in calendar.sessions_in_range(start, end)]


def all_days(sessions: Mapping[str, Sequence[date]]) -> list[date]:
    """Every day on which any of these markets was open, once each."""
    return sorted(set().union(*sessions.values()))

"""The sessions of the US stock exchanges."""

from __future__ import annotations

from datetime import date, timedelta

from src.core.errors import StrategyBacktestError


__all__: list[str] = ["us_sessions"]

_PADDING = timedelta(days=14)
"""The calendar only answers for dates well inside the range that it was built for."""


def us_sessions(start: date, end: date) -> list[date]:
    """All days from *start* to *end*, both included, on which the New York Stock Exchange was open."""
    try:
        import exchange_calendars  # type: ignore[import-untyped]
    except ImportError as exc:
        msg = "The exchange calendar is not installed. Run `uv sync --extra dev --extra research`."
        raise StrategyBacktestError(msg) from exc
    if start > end:
        return []
    calendar = exchange_calendars.get_calendar("XNYS", start=start - _PADDING, end=end + _PADDING)
    return [stamp.date() for stamp in calendar.sessions_in_range(start, end)]

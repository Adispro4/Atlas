"""Times, ages and amounts as the pages show them (R5, R42)."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING

from markupsafe import Markup

from src.core.markets import US


if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

    from src.core.markets import Market


__all__: list[str] = [
    "MINUS",
    "NONE",
    "age_in_words",
    "day_names",
    "file_size",
    "local_time",
    "mask_account",
    "money",
    "percent",
]

_ISO_DAY = re.compile(r"(?<![\w-])\d{4}-\d{2}-\d{2}(?![\w-])")

MINUS = "\u2212"
NONE = "\u2013"
"""Shown where there is no value."""
_SPACE = "\u00a0"
_CENT = Decimal("0.01")
_ACCOUNT = re.compile(r"^([A-Za-z]{0,2})")
_SHOWN_DIGITS = 3
_SHORTEST_PARTLY_SHOWN = 6


def _parse(value: datetime | str) -> datetime:
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    if moment.tzinfo is None:
        msg = f"time without a time zone: {value}"
        raise ValueError(msg)
    return moment


def day_names(text: str) -> str:
    """*text* with its days as "28 Dec 2023". Commands and logs write them as 2023-12-28."""

    def words(found: re.Match[str]) -> str:
        try:
            day = date.fromisoformat(found[0])
        except ValueError:
            return found[0]
        return f"{day.day} {day:%b %Y}"

    return _ISO_DAY.sub(words, text)


def local_time(value: datetime | str | None, zone: ZoneInfo, market: Market = US) -> Markup | str:
    """A ``<time>`` in *zone*, with the time at the exchange of *market* as its title."""
    if value is None:
        return NONE
    moment = _parse(value)
    local = moment.astimezone(zone)
    exchange = moment.astimezone(market.zone)
    return Markup('<time datetime="{}" title="{}: {}">{}</time>').format(
        moment.astimezone(UTC).isoformat(),
        market.city,
        f"{exchange.day} {exchange:%b %Y, %H:%M} {exchange.tzname()}",
        f"{local.day} {local:%b %Y, %H:%M}",
    )


def age_in_words(value: datetime | str | None, now: datetime | None = None) -> str:
    """How long ago *value* was, in the largest whole unit."""
    if value is None:
        return NONE
    seconds = ((now or datetime.now(UTC)) - _parse(value)).total_seconds()
    if seconds <= -60:  # noqa: PLR2004 - a minute of difference between two clocks is nothing
        return "in the future"
    if seconds < 60:  # noqa: PLR2004
        return "just now"
    for length, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= length:
            count = int(seconds // length)
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


def _rounded(value: Decimal | float | int) -> Decimal:
    # str() first: Decimal(2.675) is a little below 2.675 and would round down.
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if not number.is_finite():
        msg = f"not a number: {value}"
        raise ValueError(msg)
    return number.quantize(_CENT, rounding=ROUND_HALF_UP)


def money(value: Decimal | float | int | None, currency: str) -> str:
    """An amount with its currency, such as ``USD 1,234.50``."""
    if value is None:
        return NONE
    amount = _rounded(value)
    sign = MINUS if amount < 0 else ""
    return f"{currency}{_SPACE}{sign}{abs(amount):,.2f}"


def percent(value: Decimal | float | int | None) -> str:
    """A share of one as a percentage: 0.0123 is ``1.23%``."""
    if value is None:
        return NONE
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    amount = _rounded(number * 100)
    sign = MINUS if amount < 0 else ""
    return f"{sign}{abs(amount):,.2f}%"


def mask_account(account: str | None) -> str:
    """An account number with only its letters and last three characters, such as ``DU…567``."""
    if account is None:
        return NONE
    if len(account) < _SHORTEST_PARTLY_SHOWN:
        return "\u2026"
    letters = _ACCOUNT.match(account)
    return f"{letters.group(1) if letters else ''}\u2026{account[-_SHOWN_DIGITS:]}"


def file_size(size: int | None) -> str:
    """A number of bytes in the unit that fits."""
    if size is None:
        return NONE
    if size < 1024:  # noqa: PLR2004
        return f"{size} B"
    amount = size / 1024
    for unit in ("kB", "MB"):
        if amount < 1024:  # noqa: PLR2004
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} GB"

"""How an account or a strategy did: returns, drawdown, Sharpe and the results of its closings (R48, R49).

Only arithmetic: the dashboard reads the databases and shows what comes out here.
Money is in ``Decimal`` and in one currency throughout, returns are shares of one.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.backtest_results import drawdowns


if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


__all__: list[str] = [
    "LEAST_DAYS",
    "SHARPE_DAYS",
    "Closing",
    "Fill",
    "closings",
    "daily_profits",
    "daily_returns",
    "falls_of",
    "paid_for_positions",
    "running_sharpe",
    "strung_curve",
    "weekdays_without_row",
]

SHARPE_DAYS = 60
"""The "running" Sharpe ratio is that of the last sessions."""
LEAST_DAYS = 20
"""With fewer returns a Sharpe ratio is a guess."""
_TRADING_DAYS = 252
"""As in ``src/backtest/metrics.py``, so that a figure of trading compares with that of a backtest."""
_NO_SPREAD = 1e-12
"""Equal returns can differ in the last bit of a float, which would give a huge ratio."""
_ZERO = Decimal(0)


def daily_profits(totals: Sequence[Decimal]) -> list[Decimal]:
    """The profit of each row from the profits since the start. The first row counts from zero."""
    return [total - (totals[index - 1] if index else _ZERO) for index, total in enumerate(totals)]


def daily_returns(
    profits: Sequence[Decimal], capitals: Sequence[Decimal | None], first_capital: Decimal | None
) -> list[float | None]:
    """The profit of each row as a share of what there was to work with before it.

    That is the capital of the row before, and *first_capital* for the first row.
    A row without a capital keeps the last one there was. ``None`` while none is known.
    """
    found: list[float | None] = []
    known = first_capital
    for index, (profit, capital) in enumerate(zip(profits, capitals, strict=True)):
        base = first_capital if index == 0 else known
        found.append(float(profit / base) if base is not None and base > 0 else None)
        if capital is not None:
            known = capital
    return found


def strung_curve(returns: Sequence[float | None]) -> list[float | None]:
    """The value of 1 put in before the first return. ``None`` until there is one."""
    value: float | None = None
    found: list[float | None] = []
    for share in returns:
        if share is not None:
            value = (1.0 if value is None else value) * (1.0 + share)
        found.append(value)
    return found


def falls_of(curve: Sequence[float | None]) -> list[float | None]:
    """How far below its highest value so far the curve is, the start included: 0 or less."""
    falls = iter(drawdowns(1.0, [value for value in curve if value is not None]))
    return [None if value is None else next(falls) for value in curve]


def running_sharpe(returns: Sequence[float | None], window: int | None = None) -> float | None:
    """Annualised mean divided by the standard deviation (n - 1) of the last *window* returns, or of all.

    ``None`` with fewer than 20 returns, or if they do not differ at all.
    """
    known = [value for value in returns if value is not None]
    if window is not None:
        known = known[-window:]
    if len(known) < LEAST_DAYS:
        return None
    spread = statistics.stdev(known)
    if not spread > _NO_SPREAD:
        return None
    return statistics.fmean(known) / spread * math.sqrt(_TRADING_DAYS)


def weekdays_without_row(days: Sequence[date]) -> int:
    """How many weekdays from the first to the last of the *days* have none. Holidays are among them."""
    if not days:
        return 0
    known = set(days)
    first, last = min(known), max(known)
    between = (first + timedelta(days=number) for number in range((last - first).days + 1))
    return sum(1 for day in between if day.weekday() < 5 and day not in known)  # noqa: PLR2004 - Saturday is 5


# ── Closings ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Fill:
    """A row of ``strategy_trades`` in one view currency. Amounts that are not stored are ``None``."""

    symbol: str
    day: date
    bought: bool
    quantity: Decimal
    price: Decimal
    order: int
    """The permanent number of the order, 0 for a change that no order made."""
    commission: Decimal | None
    price_pnl: Decimal | None
    currency_pnl: Decimal | None
    reason: str | None
    currency: str
    """In which the price is."""
    estimated: bool = False


@dataclass(frozen=True)
class Closing:
    """Shares that one order closed. ``result`` is after the commissions of buying and selling them."""

    symbol: str
    long: bool
    quantity: Decimal
    opened: date
    """The day of the first of the closed shares."""
    entry_price: Decimal
    closed: date
    exit_price: Decimal
    result: Decimal | None
    reason: str | None
    currency: str
    order: int
    estimated: bool


@dataclass(frozen=True)
class _Taken:
    """Shares of one lot that a fill closed, with their part of its commission."""

    quantity: Decimal
    price: Decimal
    day: date
    commission: Decimal | None
    estimated: bool


@dataclass
class _Lot:
    quantity: Decimal
    price: Decimal
    day: date
    commission: Decimal | None
    bought: bool
    estimated: bool


def closings(fills: Sequence[Fill]) -> list[Closing]:
    """One line for each closing, in the order of the *fills*, which is that of time.

    Shares that were bought first are closed first, as in the virtual ledger, so
    the stored profit of a fill belongs to the shares that are matched here. A
    fill that closes a position and opens the other side is split.
    """
    lots: dict[str, list[_Lot]] = {}
    found: list[Closing] = []
    for fill in fills:
        if taken := _match(lots.setdefault(fill.symbol, []), fill):
            _append(found, _closing(fill, taken))
    return found


def paid_for_positions(books: Iterable[Sequence[Fill]], days: Sequence[date]) -> list[dict[str, Decimal]]:
    """What the open positions had cost at the end of each of the *days*, by the currency of their price.

    *books* holds the fills of one strategy each, oldest first, because a strategy
    closes only its own shares. Shares that were bought first are closed first.
    The *days* must be in order. A short position ties up no cash in the way a
    bought one does: it counts with the absolute cost, which is what it was sold
    for. Commissions are not counted. A currency without a position on a day is
    not in that day's answer.
    """
    found: list[dict[str, Decimal]] = [{} for _ in days]
    for fills in books:
        lots: dict[str, list[_Lot]] = {}
        currencies: dict[str, str] = {}
        ordered = sorted(fills, key=lambda fill: fill.day)  # stable: fills of one day keep their order
        next_fill = 0
        for day, total in zip(days, found, strict=True):
            while next_fill < len(ordered) and ordered[next_fill].day <= day:
                fill = ordered[next_fill]
                currencies[fill.symbol] = fill.currency
                _match(lots.setdefault(fill.symbol, []), fill)
                next_fill += 1
            for symbol, held in lots.items():
                if held:
                    cost = sum((lot.price * lot.quantity for lot in held), _ZERO)
                    total[currencies[symbol]] = total.get(currencies[symbol], _ZERO) + abs(cost)
    return found


def _match(held: list[_Lot], fill: Fill) -> list[_Taken]:
    """Book *fill* against the lots of its symbol, and return the shares that it closed."""
    taken: list[_Taken] = []
    left = fill.quantity
    while left > 0 and held and held[0].bought != fill.bought:
        lot = held[0]
        part = min(lot.quantity, left)
        commission = None if lot.commission is None else lot.commission * part / lot.quantity
        taken.append(_Taken(part, lot.price, lot.day, commission, lot.estimated))
        if part == lot.quantity:
            held.pop(0)
        else:
            lot.quantity -= part
            if lot.commission is not None and commission is not None:
                lot.commission -= commission
        left -= part
    if left > 0:
        commission = None if fill.commission is None else fill.commission * left / fill.quantity
        held.append(_Lot(left, fill.price, fill.day, commission, fill.bought, fill.estimated))
    return taken


def _closing(fill: Fill, taken: Sequence[_Taken]) -> Closing:
    quantity = sum((lot.quantity for lot in taken), _ZERO)
    cost = sum((lot.price * lot.quantity for lot in taken), _ZERO)
    return Closing(
        symbol=fill.symbol,
        long=not fill.bought,
        quantity=quantity,
        opened=min(lot.day for lot in taken),
        entry_price=cost / quantity,
        closed=fill.day,
        exit_price=fill.price,
        result=_result(fill, quantity, taken),
        reason=fill.reason,
        currency=fill.currency,
        order=fill.order,
        estimated=fill.estimated or any(lot.estimated for lot in taken),
    )


def _result(fill: Fill, quantity: Decimal, taken: Sequence[_Taken]) -> Decimal | None:
    """The stored profit less the commissions, or ``None`` if one of them is not stored."""
    if fill.price_pnl is None or fill.currency_pnl is None or fill.commission is None:
        return None
    paid = fill.commission * quantity / fill.quantity
    for lot in taken:
        if lot.commission is None:
            return None
        paid += lot.commission
    return fill.price_pnl + fill.currency_pnl - paid


def _append(found: list[Closing], new: Closing) -> None:
    """Add *new*, or join it to the last line if it is a further part of the same order."""
    last = found[-1] if found else None
    if last is None or not new.order or (last.order, last.symbol, last.long) != (new.order, new.symbol, new.long):
        found.append(new)
        return
    quantity = last.quantity + new.quantity
    result = None if last.result is None or new.result is None else last.result + new.result
    found[-1] = Closing(
        symbol=new.symbol,
        long=new.long,
        quantity=quantity,
        opened=min(last.opened, new.opened),
        entry_price=(last.entry_price * last.quantity + new.entry_price * new.quantity) / quantity,
        closed=new.closed,
        exit_price=(last.exit_price * last.quantity + new.exit_price * new.quantity) / quantity,
        result=result,
        reason=new.reason,
        currency=new.currency,
        order=new.order,
        estimated=last.estimated or new.estimated,
    )

"""What the page of one strategy of an account shows (R21, R48, R49, R68).

It only reads. A strategy stays visible after it has left the portfolio, as long
as a database of the account knows it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN, SYMBOL_PATTERN
from src.core.performance import closings
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard import activity, figures
from src.dashboard.account_view import account_page, stored_entry
from src.dashboard.backtest_shared import day_words, prices_root, reason_words
from src.dashboard.formatting import NONE, money, percent
from src.dashboard.overview_view import position_rows
from src.dashboard.performance import read_equity
from src.dashboard.price_data import READ_ERRORS, chart_time, real_bars
from src.dashboard.store import read_holdings
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from collections.abc import Sequence

    import pandas as pd

    from src.core.performance import Closing, Fill
    from src.dashboard.account_view import Entry
    from src.dashboard.overview_view import PositionRow
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = [
    "StrategyPage",
    "bars_of",
    "chart_symbols",
    "curves_of",
    "equity_table_of",
    "known_strategy",
    "strategy_page",
    "trades_of",
]

_TRADES_PER_PAGE = 25
_SIGNALS_SHOWN = 20
_DAYS_PER_PAGE = 50
_BEFORE_FIRST_TRADE = timedelta(days=90)
_WITHOUT_TRADES = timedelta(days=730)

_REASON_WORDS = {
    "signal": "Closing rule",
    "operator": "Closed by you",
    "kill_switch": "Kill switch",
    "outside": "Changed outside Atlas",
}
_LEVELS = {0: "As expected.", 1: "Look at it when you can.", 2: "Look at it soon."}


@dataclass(frozen=True)
class TradeRow:
    symbol: str
    side: str
    quantity: str
    opened: str
    entry: str
    """In the currency of the listing, as the exit."""
    closed: str
    exit: str
    result: str
    reason: str


@dataclass(frozen=True)
class SignalLine:
    at: datetime
    symbol: str
    wanted: str
    outcome: str
    reason: str


@dataclass(frozen=True)
class StrategyPage:
    """The part of the page that is drawn again while it is open."""

    account: Account
    name: str
    entry: Entry
    in_account: bool
    """Whether the account page lists it, that is, it is in the portfolio, runs or holds something."""
    schedule: str | None
    parameters: list[tuple[str, str]]
    positions: list[PositionRow]
    drift: list[str]
    problems: tuple[str, ...]


def known_strategy(dashboard: Dashboard, mode: str, name: str) -> bool:
    """Whether the portfolio, the trading process or a database of the account knows *name*."""
    if len(name) > NAME_MAX_LENGTH or not NAME_PATTERN.fullmatch(name):
        return False
    page = account_page(dashboard, mode)
    return name in {entry.name for entry in page.entries} or name in activity.known_names(page.account)


def strategy_page(dashboard: Dashboard, mode: str, name: str) -> StrategyPage:
    page = account_page(dashboard, mode)
    account = page.account
    currency = dashboard.setting("currency", "GBP")
    holdings = read_holdings(account)
    book = read_equity(account, currency)
    listed = next((entry for entry in page.entries if entry.name == name), None)
    entry = listed or stored_entry(holdings, name)
    if listed is None:
        entry.figures = figures.strategy_figures(book.strategies.get(name), currency)
    schedule, parameters = _rules(account, entry)
    drift, drift_problem = _drift_words(account, name)
    positions = [row for row in position_rows(holdings.positions, holdings, book) if row.strategy == name]
    return StrategyPage(
        account=account,
        name=name,
        entry=entry,
        in_account=listed is not None,
        schedule=schedule,
        parameters=parameters,
        positions=positions,
        drift=drift,
        problems=tuple(dict.fromkeys([*page.problems, *filter(None, [drift_problem])])),
    )


def _rules(account: Account, entry: Entry) -> tuple[str | None, list[tuple[str, str]]]:
    """Schedule and numbers of its release."""
    if entry.release is None:
        return None, []
    try:
        form = ReleaseStore.for_mode(account.releases_db, account.mode).get(entry.name).form
    except (ReleaseError, OSError):
        return None, []  # the entry says why there is no release
    return form.schedule, [(str(key), str(value)) for key, value in form.parameters.items()]


def _drift_words(account: Account, name: str) -> tuple[list[str], str | None]:
    try:
        check = activity.read_drift_check(account, name)
    except activity.UNREADABLE as exc:
        return [], f"{account.state_db.name} cannot be read: {exc}"
    if check is None:
        return ["Not measured yet."], None
    lines = [f"Last checked for {day_words(check.day)}. {_LEVELS.get(check.level, _LEVELS[2])}"]
    since = "" if check.highest_on is None else f" of {day_words(check.highest_on)}"
    lines.append(f"It is {percent(check.fall)} below its highest point{since}.")
    if check.look_limit is not None and check.act_limit is not None:
        lines.append(
            f"A fall of {percent(check.look_limit)} asks for a look, one of {percent(check.act_limit)} for a look soon."
        )
    else:
        lines.append("Its release says nothing about what to expect, so no fall is judged.")
    return lines, None


# ── Curves ───────────────────────────────────────────────────────────────


def curves_of(dashboard: Dashboard, account: Account, name: str) -> dict[str, object]:
    """One line with its drawdown, in the shape of the curves of a backtest."""
    currency = dashboard.setting("currency", "GBP")
    series = read_equity(account, currency).strategies.get(name)
    days = [] if series is None else series.days
    line = None if series is None else figures.curve_line(name, days, series)
    return {
        "currency": currency,
        "days": [day.isoformat() for day in days],
        "portfolio": line,
        "strategies": [],
        "holding": {},
    }


def equity_table_of(
    dashboard: Dashboard, account: Account, name: str, page: int
) -> tuple[list[str], list[list[str]], int, int]:
    """The values of the curve, the newest day first."""
    currency = dashboard.setting("currency", "GBP")
    series = read_equity(account, currency).strategies.get(name)
    if series is None:
        return [], [], 1, 1
    line = figures.curve_line(name, series.days, series)
    returns, falls = line["return"], line["drawdown"]
    assert isinstance(returns, list)
    assert isinstance(falls, list)
    rows = [
        [
            day_words(row.day),
            money(row.profit, currency),
            NONE if value is None else percent(value / 100),
            NONE if fall is None else percent(fall / 100),
        ]
        for row, value, fall in zip(series.rows, returns, falls, strict=True)
    ]
    rows.reverse()
    pages = max(1, math.ceil(len(rows) / _DAYS_PER_PAGE))
    number = min(max(page, 1), pages)
    part = rows[(number - 1) * _DAYS_PER_PAGE : number * _DAYS_PER_PAGE]
    return ["Day", "Profit since the start", "Return", "Drawdown"], part, number, pages


# ── Trades and signals ───────────────────────────────────────────────────


def _fills(dashboard: Dashboard, account: Account, name: str, currency: str) -> tuple[list[Fill], str | None]:
    execution = dashboard.settings.research.execution

    def day_of(symbol: str, moment: datetime) -> date:
        return moment.astimezone(execution.market_of(symbol).zone).date()

    try:
        return activity.read_fills(account, name, currency, day_of), None
    except activity.UNREADABLE as exc:
        return [], f"{account.state_db.name} cannot be read: {exc}"


def _trade_row(line: Closing, currency: str) -> TradeRow:
    result = figures.signed_money(line.result, currency) if line.result is not None else "Not stored"
    if line.estimated:
        result += " (estimated price)"
    reason = line.reason or ""
    return TradeRow(
        symbol=line.symbol,
        side="long" if line.long else "short",
        quantity=f"{line.quantity.normalize():f}",
        opened=day_words(line.opened),
        entry=money(line.entry_price, line.currency),
        closed=day_words(line.closed),
        exit=money(line.exit_price, line.currency),
        result=result,
        reason=_REASON_WORDS.get(reason) or reason_words(reason),
    )


def trades_of(
    dashboard: Dashboard, account: Account, name: str, page: int
) -> tuple[list[TradeRow], int, int, str | None]:
    """One page of the closings, the newest first, with its number, the number of pages and a problem."""
    currency = dashboard.setting("currency", "GBP")
    fills, problem = _fills(dashboard, account, name, currency)
    found = closings(fills)[::-1]
    pages = max(1, math.ceil(len(found) / _TRADES_PER_PAGE))
    number = min(max(page, 1), pages)
    part = found[(number - 1) * _TRADES_PER_PAGE : number * _TRADES_PER_PAGE]
    return [_trade_row(line, currency) for line in part], number, pages, problem


def signals_of(account: Account, name: str) -> tuple[list[SignalLine], str | None]:
    """The newest signals."""
    try:
        rows = activity.read_signals(account, name, _SIGNALS_SHOWN)
    except activity.UNREADABLE as exc:
        return [], f"{account.audit_db.name} cannot be read: {exc}"
    return [
        SignalLine(row.at, row.symbol or NONE, row.wanted, row.outcome_words, row.reason or NONE) for row in rows
    ], None


# ── The price chart ──────────────────────────────────────────────────────


def chart_symbols(dashboard: Dashboard, account: Account, name: str, extra: Sequence[str] = ()) -> list[str]:
    """What it holds comes first, then what it traded, newest first, then what its release names."""
    fills, _problem = _fills(dashboard, account, name, dashboard.setting("currency", "GBP"))
    held = [p.symbol for p in read_holdings(account).positions if p.strategy_name == name]
    found = dict.fromkeys([*held, *(fill.symbol for fill in reversed(fills)), *extra])
    return [symbol for symbol in found if SYMBOL_PATTERN.fullmatch(symbol)]


def stored_bars(dashboard: Dashboard, symbol: str) -> tuple[pd.DataFrame | None, str | None]:
    """The stored daily bars of *symbol*, or why there is no chart."""
    try:
        stored = ParquetStore(prices_root(dashboard)).read(symbol, "STK", "1 day")
    except READ_ERRORS as exc:
        return None, f"The stored prices of {symbol} cannot be read: {exc}"
    if stored is None or real_bars(stored).empty:
        return (
            None,
            f"There are no stored daily prices of {symbol}, so there is no chart. Download them on the Data page.",
        )
    return real_bars(stored), None


def bars_of(dashboard: Dashboard, account: Account, name: str, symbol: str) -> dict[str, object] | str:
    """The bars and trade marks of the chart, or why there is none."""
    bars, problem = stored_bars(dashboard, symbol)
    if bars is None:
        return problem or "There are no stored prices."
    currency = dashboard.setting("currency", "GBP")
    fills, _ = _fills(dashboard, account, name, currency)
    own = [fill for fill in fills if fill.symbol == symbol]
    last = bars.index[-1].date()
    first = own[0].day - _BEFORE_FIRST_TRADE if own else last - _WITHOUT_TRADES
    window = bars[[stamp.date() >= first for stamp in bars.index]]
    points = []
    for stamp, o, h, low, c, volume in window[["open", "high", "low", "close", "volume"]].itertuples(name=None):
        point = {"time": chart_time(stamp, True), "open": o, "high": h, "low": low, "close": c}
        if math.isfinite(volume):
            point["volume"] = volume
        points.append(point)
    days = {str(point["time"]) for point in points}
    marks = [mark for mark in _marks(own, currency) if mark["time"] in days]
    return {
        "daily": True,
        "bars": points,
        "markers": [],
        "trades": marks,
        "note": "Stored daily prices. A trade on a day without a stored price is not marked.",
    }


def _marks(fills: Sequence[Fill], currency: str) -> list[dict[str, object]]:
    """An arrow for each fill that opens, and one with its result for each that closes, oldest first."""
    results = {(line.closed, line.order, line.long): line.result for line in closings(fills)}
    held = 0.0
    marks: list[dict[str, object]] = []
    for fill in fills:
        signed = float(fill.quantity) * (1 if fill.bought else -1)
        closes = held * signed < 0
        price = money(fill.price, fill.currency)
        if closes:
            result = results.get((fill.day, fill.order, not fill.bought))
            gain = result is not None and result > 0
            outcome = NONE if result is None else f"{'gain' if gain else 'loss'} {money(result, currency)}"
            why = _REASON_WORDS.get(fill.reason or "") or reason_words(fill.reason)
            marks.append(
                {
                    "time": fill.day.isoformat(),
                    "buy": fill.bought,
                    "kind": "gain" if gain else "loss",
                    "text": f"{'Bought back' if fill.bought else 'Sold'} at {price}, {why.lower()}, {outcome}",
                }
            )
        if not closes or abs(signed) > abs(held):
            marks.append(
                {
                    "time": fill.day.isoformat(),
                    "buy": fill.bought,
                    "kind": "entry",
                    "text": f"{'Bought' if fill.bought else 'Sold short'} at {price}",
                }
            )
        held += signed
    marks.sort(key=lambda mark: str(mark["time"]))
    return marks

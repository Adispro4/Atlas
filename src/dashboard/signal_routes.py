"""The page of signals and orders of each account, and the details of one row (R36)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from starlette.exceptions import HTTPException

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN, ORPHAN_STRATEGY_NAME, SYMBOL_PATTERN
from src.core.markets import US
from src.dashboard.formatting import money, percent
from src.dashboard.log_lines import read_log_lines
from src.dashboard.signal_words import (
    OUTCOMES,
    cause_words,
    describe,
    kind_words,
    order_state,
    reason_words,
    shares,
)
from src.dashboard.signals import day_of, read_history


if TYPE_CHECKING:
    from starlette.datastructures import QueryParams
    from starlette.responses import HTMLResponse

    from src.core.markets import Market
    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account
    from src.dashboard.signal_words import Described
    from src.dashboard.signals import Entry, History, Order


__all__: list[str] = ["PAGES", "router"]

PAGES: tuple[Page, ...] = ()
"""The page of an account links it, because the number of accounts is not known here."""

router = APIRouter()

PAGE_SIZE = 50
_MOST_DAYS = 250
"""Days that the filter offers. Older ones are reached through "All days"."""
_BEFORE = timedelta(minutes=1)
_AFTER_SIGNAL = timedelta(minutes=5)
_AFTER_FILL = timedelta(minutes=1)
_KINDS_OF_KEY = frozenset("sof")


@dataclass(frozen=True)
class _Filters:
    """What the address asks for. An empty value means no filter, and for the day the newest one."""

    day: str = ""
    strategy: str = ""
    symbol: str = ""
    outcome: str = ""
    page: int = 1

    def query(self, page: int | None = None) -> str:
        values = {"day": self.day, "strategy": self.strategy, "symbol": self.symbol, "outcome": self.outcome}
        number = self.page if page is None else page
        if number > 1:
            values["page"] = str(number)
        return urlencode({key: value for key, value in values.items() if value})


@dataclass(frozen=True)
class _Row:
    entry: Entry
    words: Described


@dataclass(frozen=True)
class _Listing:
    """What the part of the page that refreshes itself shows."""

    rows: list[_Row]
    total: int
    day: str
    """``all``, a day, or empty while there are no rows."""
    day_words: str
    page: int
    pages: int
    live: bool
    """The newest rows are shown, so the part keeps asking."""
    days: list[tuple[str, str]]
    strategies: list[str]
    symbols: list[str]
    problems: tuple[str, ...]


def _dashboard(request: Request, mode: str) -> Dashboard:
    dashboard: Dashboard = request.app.state.dashboard
    if mode not in dashboard.trading:
        raise HTTPException(404)
    return dashboard


def _account(dashboard: Dashboard, mode: str) -> Account:
    return next(account for account in dashboard.settings.accounts if account.mode == mode)


def _filters(values: QueryParams) -> _Filters:
    day, strategy, symbol, outcome, page = (
        values.get(name, "").strip() for name in ("day", "strategy", "symbol", "outcome", "page")
    )
    if strategy and not (
        strategy == ORPHAN_STRATEGY_NAME or (len(strategy) <= NAME_MAX_LENGTH and NAME_PATTERN.fullmatch(strategy))
    ):
        raise HTTPException(400)
    if (symbol and not SYMBOL_PATTERN.fullmatch(symbol)) or (outcome and outcome not in OUTCOMES):
        raise HTTPException(400)
    if day not in ("", "all"):
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError as exc:
            raise HTTPException(400) from exc
    if page and not (page.isascii() and page.isdigit() and len(page) <= 6 and int(page) >= 1):  # noqa: PLR2004
        raise HTTPException(400)
    return _Filters(day, strategy, symbol, outcome, int(page or 1))


def _market(dashboard: Dashboard, symbol: str | None) -> tuple[Market, str]:
    """The market and the currency of the price of *symbol*."""
    if symbol is None:
        return US, ""
    execution = dashboard.settings.research.execution
    return execution.market_of(symbol), execution.listing(symbol).currency


def _row(dashboard: Dashboard, entry: Entry, now: datetime) -> _Row:
    market, currency = _market(dashboard, entry.symbol)
    return _Row(entry, describe(entry, currency, market, now))


def _words_of_day(day: date) -> str:
    return f"{day.day} {day:%b %Y}"


def _listing(dashboard: Dashboard, history: History, filters: _Filters, now: datetime) -> _Listing:
    matching = [
        entry
        for entry in history.entries
        if filters.strategy in ("", entry.strategy_name) and filters.symbol in ("", entry.symbol)
    ]
    rows: list[_Row] | None = None
    if filters.outcome:
        # The words say what became of a row, so all have to be made before this filter.
        rows = [row for row in (_row(dashboard, e, now) for e in matching) if filters.outcome in row.words.outcomes]
        matching = [row.entry for row in rows]
    days = sorted({day_of(entry.at) for entry in matching}, reverse=True)
    day = filters.day or (days[0].isoformat() if days else "")
    selected = matching if day in ("", "all") else [e for e in matching if day_of(e.at).isoformat() == day]
    pages = max(1, math.ceil(len(selected) / PAGE_SIZE))
    page = min(filters.page, pages)
    shown = selected[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    if rows is None:
        visible = [_row(dashboard, entry, now) for entry in shown]
    else:
        keys = {entry.key for entry in shown}
        visible = [row for row in rows if row.entry.key in keys]
    newest = max((day_of(entry.at) for entry in history.entries), default=None)
    live = filters.day == "" or (day == "all" and page == 1) or day == (newest.isoformat() if newest else "")
    offered = [(value.isoformat(), _words_of_day(value)) for value in days[:_MOST_DAYS]]
    if day not in ("", "all") and day not in dict(offered):
        offered.insert(0, (day, _words_of_day(date.fromisoformat(day))))
    return _Listing(
        rows=visible,
        total=len(selected),
        day=day,
        day_words="all days" if day == "all" else _words_of_day(date.fromisoformat(day)) if day else "",
        page=page,
        pages=pages,
        live=live,
        days=offered,
        strategies=sorted({e.strategy_name for e in history.entries} | ({filters.strategy} - {""})),
        symbols=sorted({e.symbol for e in history.entries if e.symbol} | ({filters.symbol} - {""})),
        problems=history.problems,
    )


def _context(request: Request, mode: str) -> tuple[Dashboard, dict[str, Any]]:
    dashboard = _dashboard(request, mode)
    filters = _filters(request.query_params)
    account = _account(dashboard, mode)
    listing = _listing(dashboard, read_history(account), filters, datetime.now(UTC))
    return dashboard, {"account": account, "filters": filters, "listing": listing, "outcomes": OUTCOMES}


@router.get("/trading/{mode}/signals")
def signals_page(request: Request, mode: str) -> HTMLResponse:
    """All signals and orders of an account, filtered by the address."""
    dashboard, context = _context(request, mode)
    title = f"Signals and orders, {_account(dashboard, mode).label}"
    return dashboard.page("signals.html", f"/trading/{mode}", title=title, **context)


@router.get("/parts/trading/{mode}/signals")
def signals_part(request: Request, mode: str) -> HTMLResponse:
    """The rows alone, for the refresh."""
    dashboard, context = _context(request, mode)
    return dashboard.render("parts/signals.html", **context)


# ── Details of one row ───────────────────────────────────────────────────


def _signal_facts(dashboard: Dashboard, entry: Entry, currency: str) -> list[tuple[str, object]]:
    """The values that the strategy worked with, each with its unit."""
    signal = entry.signal
    if signal is None:
        return []
    local = dashboard.templates.filters["local_time"]
    facts: list[tuple[str, object]] = [("Recorded", local(signal.at, entry.symbol))]
    if signal.bar_time is not None:
        facts.append(("Prices up to", _words_of_day(signal.bar_time.date())))
    if signal.target_quantity is not None:
        facts.append(("Position wanted", f"{shares(signal.target_quantity)} shares of {signal.symbol}"))
    if signal.confidence is not None and signal.signal:
        facts.append(("Confidence", percent(signal.confidence)))
    facts += _price_facts(entry, currency)
    base = signal.base_currency
    if signal.capital is not None and base:
        facts.append(("Capital of the strategy", money(signal.capital, base)))
    if signal.account_equity is not None and base:
        facts.append(("Equity of the account", money(signal.account_equity, base)))
    if base:
        facts.append(("Base currency", base))
    if signal.entry_block:
        facts.append(("Could not open positions", reason_words(signal.entry_block)))
    if signal.reason:
        facts.append(("Reason", reason_words(signal.reason)))
    if entry.waited_since is not None:
        facts.append(("First waited for the sells", local(entry.waited_since, entry.symbol)))
    if signal.release_id:
        facts.append(("Release", signal.release_id))
    return facts


def _price_facts(entry: Entry, currency: str) -> list[tuple[str, object]]:
    signal = entry.signal
    assert signal is not None
    facts: list[tuple[str, object]] = []
    if signal.last_price is not None:
        facts.append(("Last price", money(signal.last_price, currency)))
    if signal.limit_price is not None:
        facts.append(("Limit of the strategy", money(signal.limit_price, currency)))
    # A strategy without brackets records the same placeholder for both, which is no price.
    if signal.signal and signal.stop_price and signal.stop_price != signal.target_price:
        facts.append(("Stop loss wanted", money(signal.stop_price, currency)))
        if signal.target_price:
            facts.append(("Target wanted", money(signal.target_price, currency)))
    return facts


def _order_view(dashboard: Dashboard, order: Order, currency: str, market: Market, now: datetime) -> dict[str, object]:
    local = dashboard.templates.filters["local_time"]
    if order.protects:
        role = cause_words(order.exit_reason)
    elif order.exit_reason:
        role = f"Closes. {cause_words(order.exit_reason)}"
    else:
        role = "Entry"
    price = "at the market price"
    if order.waits_for_level and order.stop_price is not None:
        price = f"from {money(order.stop_price, currency)}"
        if order.limit_price is not None:
            price += f", at {money(order.limit_price, currency)} at worst"
    elif (own := order.limit_price if order.limit_price is not None else order.stop_price) is not None:
        price = money(own, currency)
    error = None
    if order.text:
        number = f"Error {order.error_code}: " if order.error_code else ""
        # IBKR ends its note on a cancel with "- reason:" and no reason.
        error = f"{number}{reason_words(order.text.strip().removesuffix('- reason:').rstrip())}"
    return {
        "role": role,
        "what": f"{order.action.capitalize()} {shares(order.quantity)} {order.symbol}",
        "kind": kind_words(order),
        "price": price,
        "state": order_state(order, currency, market, now)[0],
        "created": local(order.created, order.symbol),
        "updated": local(order.updated, order.symbol),
        "error": error,
    }


def _fill_views(dashboard: Dashboard, entry: Entry) -> list[dict[str, object]]:
    local = dashboard.templates.filters["local_time"]
    return [
        {
            "at": local(fill.at, order.symbol),
            "what": f"{fill.side.capitalize()} {shares(fill.quantity)} {order.symbol}",
            "price": money(fill.price, fill.currency) + (" (estimated)" if fill.price_unknown else ""),
            "commission": money(fill.commission, fill.commission_currency),
        }
        for order in entry.orders
        for fill in order.fills
    ]


def _windows(entry: Entry) -> list[tuple[datetime, datetime]]:
    signals = [moment for moment in (entry.waited_since, entry.at) if moment is not None]
    windows = [(moment - _BEFORE, moment + _AFTER_SIGNAL) for moment in signals]
    windows += [(fill.at - _BEFORE, fill.at + _AFTER_FILL) for order in entry.orders for fill in order.fills]
    return windows


@router.get("/trading/{mode}/signals/{key}")
def signal_details(request: Request, mode: str, key: str) -> HTMLResponse:
    """What a row holds: the values, the orders, the fills and the lines of the log."""
    dashboard = _dashboard(request, mode)
    if not (1 < len(key) <= 13 and key[0] in _KINDS_OF_KEY and key[1:].isascii() and key[1:].isdigit()):  # noqa: PLR2004
        raise HTTPException(404)
    account = _account(dashboard, mode)
    entry = next((entry for entry in read_history(account).entries if entry.key == key), None)
    if entry is None:
        raise HTTPException(404)
    now = datetime.now(UTC)
    market, currency = _market(dashboard, entry.symbol)
    names = [name for name in (entry.strategy_name, entry.symbol) if name]
    return dashboard.render(
        "parts/signal_detail.html",
        facts=_signal_facts(dashboard, entry, currency),
        orders=[_order_view(dashboard, order, currency, market, now) for order in entry.orders],
        fills=_fill_views(dashboard, entry),
        log=read_log_lines(account.log_file, _windows(entry), names),
        names=" or ".join(names),
    )

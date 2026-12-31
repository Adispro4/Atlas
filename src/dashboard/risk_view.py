"""What the Risk and capital page of an account shows (R67, R68, R75).

It only reads. The limits are those of the settings that ``live.py`` reads, counted
as the risk gate counts them: in the base currency of the account, at the newest
price, over all strategies. All else is in the currency of the switch.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.precision import to_execution_decimal
from src.dashboard import figures
from src.dashboard.backtest_shared import day_words
from src.dashboard.formatting import money, percent
from src.dashboard.money_view import (
    CURRENCY_WORDS,
    NOT_KNOWN,
    UNREADABLE,
    Held,
    bar,
    config_of,
    number_of,
    read_cash,
    read_positions,
    read_rate,
    strategy_title,
)
from src.dashboard.overview_view import loss_distances
from src.dashboard.performance import read_equity, read_session
from src.dashboard.store import table_columns, table_rows
from src.dashboard.trading_process import ProcessState


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime

    from src.core.config import SystemConfig
    from src.core.live_api import AccountValues
    from src.dashboard.money_view import Positions, Rate
    from src.dashboard.overview_view import Distance
    from src.dashboard.performance import EquityBook
    from src.dashboard.settings import Account
    from src.dashboard.trading_process import ProcessView


__all__: list[str] = ["RiskPage", "risk_page", "shares_by_day", "shares_table"]

_DAYS_PER_PAGE = 50
_SHARE_NAME = "Positions as a share of the equity"


@dataclass(frozen=True)
class LimitRow:
    title: str
    used: str
    limit: str
    left: str
    bar: float | None
    reached: bool
    note: str | None


@dataclass(frozen=True)
class Amount:
    """A bar with its numbers, for where the money is."""

    name: str
    amount: str
    share: str
    bar: float | None
    link: str | None = None


@dataclass(frozen=True)
class Broker:
    """The account as IBKR has it."""

    facts: list[tuple[str, str, str | None]]
    cash: list[tuple[str, str, str | None]]
    when: datetime | None
    """When IBKR last said it, if the process runs."""
    note: str


@dataclass(frozen=True)
class RiskPage:
    account: Account
    currency: str
    """That of the switch."""
    base: str | None
    """That of the account, ``None`` if the settings cannot be read."""
    limits: list[LimitRow]
    orders: list[tuple[str, str, str | None]]
    broker: Broker
    groups: list[tuple[str, str, list[Amount]]]
    """Title, sentence and bars."""
    where_note: str
    problems: tuple[str, ...]


def risk_page(account: Account, view: ProcessView, currency: str) -> RiskPage:
    config, config_problem = config_of(account)
    positions = read_positions(account, view)
    rate = read_rate(account)
    base = None if config is None else config.risk.base_currency
    book = read_equity(account, currency)
    base_book = book if base is None or base == currency else read_equity(account, base)
    limits = [] if config is None else _limits(account, view, config, positions, rate, base_book)
    cash = read_cash(account, view)
    broker = _broker(account, view, base)
    groups = _where(account, config, positions, rate, book)
    problems = [
        *filter(None, [config_problem, rate.problem]),
        *positions.problems,
        *cash.problems,
        *book.problems,
        *base_book.problems,
    ]
    return RiskPage(
        account=account,
        currency=currency,
        base=base,
        limits=limits,
        orders=[] if config is None else _order_limits(config),
        broker=broker,
        groups=groups,
        where_note=_where_note(positions, rate, currency),
        problems=tuple(dict.fromkeys(problems)),
    )


# ── Limits ───────────────────────────────────────────────────────────────


def _limits(
    account: Account,
    view: ProcessView,
    config: SystemConfig,
    positions: Positions,
    rate: Rate,
    book: EquityBook,
) -> list[LimitRow]:
    base = config.risk.base_currency
    current = view.state in (ProcessState.RUNNING, ProcessState.NO_CONNECTION)
    daily, kill = loss_distances(account, book, config.risk, read_session(account), current=current)
    series = book.portfolio
    equity = None if series is None else series.newest.capital
    if equity is not None and equity <= 0:
        equity = None
    return [
        _loss_row("Daily loss", daily, base),
        _loss_row("Kill switch: fall from the highest value", kill, base),
        *_symbol_rows(config, positions, rate, equity),
        *_currency_rows(config, positions, rate, equity),
    ]


def _loss_row(title: str, found: Distance, base: str) -> LimitRow:
    reached = found.words == "Reached"
    return LimitRow(
        title=title,
        used=NOT_KNOWN if found.used is None else money(found.used, base),
        limit=NOT_KNOWN if found.limit is None else money(found.limit, base),
        left="Nothing. The limit is reached." if reached else found.words,
        bar=100.0 if reached else bar(found.used, found.limit),
        reached=reached,
        note=found.note,
    )


def _room(title: str, used: Decimal | None, limit: Decimal | None, base: str, note: str | None) -> LimitRow:
    """A limit that may not be passed. Being exactly at it is allowed."""
    over = used is not None and limit is not None and used > limit
    if used is None or limit is None:
        left = NOT_KNOWN
    elif over:
        left = f"Nothing. It is {money(used - limit, base)} above the limit."
    else:
        left = money(limit - used, base)
    return LimitRow(
        title=title,
        used=NOT_KNOWN if used is None else money(used, base),
        limit=NOT_KNOWN if limit is None else money(limit, base),
        left=left,
        bar=bar(used, limit),
        reached=over,
        note=note,
    )


def _total(held: list[Held], rate: Rate, into: str, value: Callable[[Held], Decimal]) -> Decimal | None:
    """The sum in *into*, or ``None`` if one amount cannot be changed into it."""
    total = Decimal(0)
    for position in held:
        converted = rate.convert(value(position), position.currency, into)
        if converted is None:
            return None
        total += converted
    return total


def _absolute(position: Held) -> Decimal:
    return abs(position.value)


def _signed(position: Held) -> Decimal:
    return position.value


def _price_words(held: list[Held], rate: Rate, base: str) -> str:
    """What is missing or stands in for something, about the positions of one row."""
    words = []
    if any(not position.newest_price for position in held):
        words.append("No newer price is known, so the price paid counts.")
    if any(rate.convert(Decimal(1), position.currency, base) is None for position in held):
        words.append("No exchange rate is recorded, so the amount is not known.")
    return " ".join(words)


def _symbol_rows(config: SystemConfig, positions: Positions, rate: Rate, equity: Decimal | None) -> list[LimitRow]:
    base = config.risk.base_currency
    pct = to_execution_decimal(config.risk.concentration_limit_pct)
    limit = None if equity is None else equity * pct / 100
    rule = f"At most {config.risk.concentration_limit_pct:g}% of the equity in one symbol, all strategies together."
    if equity is None:
        rule += " The equity is not recorded, so the amount of the limit is not known."
    if positions.held is None:
        return [_room("Share of one symbol", None, limit, base, f"{rule} The positions are not known.")]
    if not positions.held:
        return [_room("Share of one symbol", Decimal(0), limit, base, f"{rule} Nothing is held.")]
    rows = []
    for symbol in sorted({position.symbol for position in positions.held}):
        held = [position for position in positions.held if position.symbol == symbol]
        used = _total(held, rate, base, _absolute)
        share = "" if used is None or equity is None else f" It is {percent(used / equity)} of the equity."
        note = " ".join(filter(None, [rule + share, _price_words(held, rate, base)]))
        rows.append(_room(f"Share of {symbol}", used, limit, base, note))
    return rows


def _currency_rows(config: SystemConfig, positions: Positions, rate: Rate, equity: Decimal | None) -> list[LimitRow]:
    base = config.risk.base_currency
    pct = config.risk.max_currency_exposure_pct
    limit = None
    if pct is not None and equity is not None:
        limit = equity * to_execution_decimal(pct) / 100
    rule = (
        "No limit is set for a foreign currency."
        if pct is None
        else f"At most {pct:g}% of the equity may depend on one foreign currency."
    )
    by_currency: dict[str, list[Held]] = {}
    for position in positions.held or ():
        currency = config.execution.listing(position.symbol).exposure_currency
        if currency != base:
            by_currency.setdefault(currency, []).append(position)
    if not by_currency:
        unknown = positions.held is None
        words = "The positions are not known." if unknown else "No position depends on a foreign currency."
        used = None if unknown else Decimal(0)
        return [_plain_or_room("Share in foreign currencies", used, limit, base, f"{rule} {words}", pct)]
    rows = []
    for currency, held in sorted(by_currency.items()):
        net = _total(held, rate, base, _signed)
        used = None if net is None else abs(net)
        parts = [rule]
        if used is not None and equity is not None:
            parts.append(f"It is {percent(used / equity)} of the equity.")
        if net is not None and net < 0:
            parts.append("It is a short position.")
        parts.append(_price_words(held, rate, base))
        title = f"Share that depends on {CURRENCY_WORDS.get(currency, currency)}"
        rows.append(_plain_or_room(title, used, limit, base, " ".join(filter(None, parts)), pct))
    return rows


def _plain_or_room(
    title: str, used: Decimal | None, limit: Decimal | None, base: str, note: str, pct: float | None
) -> LimitRow:
    if pct is not None:
        return _room(title, used, limit, base, note)
    words = NOT_KNOWN if used is None else money(used, base)
    return LimitRow(title, words, "No limit", "No limit", None, False, note)


def _order_limits(config: SystemConfig) -> list[tuple[str, str, str | None]]:
    risk = config.risk
    base = risk.base_currency
    return [
        ("Largest amount of one order", money(to_execution_decimal(risk.per_strategy_max_notional), base), None),
        (
            "Largest position",
            money(to_execution_decimal(risk.max_position_size), base),
            "An order is cut to this amount too, if it is the smaller one.",
        ),
        ("Most shares in one order", f"{risk.per_strategy_max_contracts:,}", None),
        (
            "Worst price of an order",
            f"{risk.price_cap_pct:g}% from the last price",
            "An order that asks for a price further away is refused.",
        ),
        (
            "Worst price before the open",
            f"{risk.entry_collar_pct:g}% from the last close",
            "An order that is sent before the market opens may pay at most this much more.",
        ),
    ]


# ── The account at IBKR ──────────────────────────────────────────────────


_WHY_DIFFERENT = (
    "The two differ because Atlas counts from the starting equity in the settings, plus what it has won and lost "
    "since. IBKR counts all the money in the account and all positions, also those that Atlas does not trade."
)


def _broker(account: Account, view: ProcessView, base: str | None) -> Broker:
    live = view.live
    if live is not None and live.account is not None:
        return _live_broker(account, live.account)
    cash = read_cash(account, view)
    note = (
        "IBKR has not sent the figures of the account yet. What is shown is the last record."
        if live is not None
        else "These are the last records. The margin is known only while Atlas runs."
    )
    facts: list[tuple[str, str, str | None]] = []
    stored = None if base is None else _recorded_value(account, base)
    if base is None:
        facts.append(("Value at IBKR", NOT_KNOWN, "The settings cannot be read."))
    elif stored is None:
        facts.append(("Value at IBKR", NOT_KNOWN, "IBKR's value has not been recorded yet."))
    else:
        day, equity, broker = stored
        words = f"Recorded for {day_words(day)}."
        facts += [
            ("Value at IBKR", money(broker, base), words),
            ("Value as Atlas counts it", money(equity, base), words),
            ("IBKR less Atlas", figures.signed_money(broker - equity, base), None),
        ]
    return Broker(facts, _cash_lines(cash.amounts, cash.note), None, f"{note} {_WHY_DIFFERENT}")


def _live_broker(account: Account, values: AccountValues) -> Broker:
    unit = values.currency
    book = read_equity(account, unit)
    series = book.portfolio
    equity = None if series is None else series.newest.capital
    worth = number_of(values.net_liquidation)

    def amount(text: str | None) -> str:
        found = number_of(text)
        return NOT_KNOWN if found is None else money(found, unit)

    atlas_note = "Nothing is recorded yet." if series is None else f"Recorded for {day_words(series.newest.day)}."
    difference = NOT_KNOWN
    if worth is not None and equity is not None:
        difference = figures.signed_money(worth - equity, unit)
    facts: list[tuple[str, str, str | None]] = [
        ("Value at IBKR", amount(values.net_liquidation), None),
        ("Value as Atlas counts it", NOT_KNOWN if equity is None else money(equity, unit), atlas_note),
        ("IBKR less Atlas", difference, None),
        ("Free funds", amount(values.available_funds), "What is left for new positions."),
        ("Excess liquidity", amount(values.excess_liquidity), "If it reaches zero, IBKR closes positions."),
        ("Initial margin", amount(values.initial_margin), "What IBKR holds back to open the positions."),
        ("Maintenance margin", amount(values.maintenance_margin), "What IBKR holds back to keep them."),
    ]
    amounts = {currency: number_of(text) for currency, text in values.cash.items() if currency != "BASE"}
    return Broker(facts, _cash_lines(amounts, None), values.at, _WHY_DIFFERENT)


def _cash_lines(amounts: Mapping[str, Decimal | None] | None, note: str | None) -> list[tuple[str, str, str | None]]:
    if not amounts:
        return [("Cash", NOT_KNOWN, note or "IBKR has not sent the cash yet.")]
    lines = []
    for currency, amount in sorted(amounts.items()):
        loan = "IBKR lends this. A loan costs interest." if amount is not None and amount < 0 else None
        words = NOT_KNOWN if amount is None else money(amount, currency)
        lines.append((f"Cash in {CURRENCY_WORDS.get(currency, currency)}", words, loan or note))
    return lines


def _recorded_value(account: Account, base: str) -> tuple[date, Decimal, Decimal] | None:
    """Day, equity of Atlas and value at IBKR of the newest row that has the latter."""
    path = account.audit_db
    try:
        if not {"currency", "broker_net_liquidation"} <= table_columns(path, "portfolio_equity"):
            return None
        found = table_rows(
            path,
            "portfolio_equity",
            "SELECT session_date, equity, broker_net_liquidation FROM portfolio_equity "
            "WHERE currency = ? AND broker_net_liquidation IS NOT NULL ORDER BY session_date DESC LIMIT 1",
            (base,),
        )
        if not found:
            return None
        day, equity, broker = found[0]
        atlas, ibkr = number_of(equity), number_of(broker)
        if atlas is None or ibkr is None:
            return None
        return date.fromisoformat(str(day)), atlas, ibkr
    except UNREADABLE:
        return None  # ``read_equity`` says that the file cannot be read


# ── Where the money is ───────────────────────────────────────────────────


def _where(
    account: Account, config: SystemConfig | None, positions: Positions, rate: Rate, book: EquityBook
) -> list[tuple[str, str, list[Amount]]]:
    if positions.held is None:
        return []
    series = book.portfolio
    equity = None if series is None else series.newest.capital
    currency = book.currency

    def bars(key: Callable[[Held], str], title: Callable[[str], str], link: bool = False) -> list[Amount]:
        groups: dict[str, list[Held]] = {}
        for position in positions.held or ():
            groups.setdefault(key(position), []).append(position)
        found = []
        for name, held in sorted(groups.items()):
            total = _total(held, rate, currency, _signed)
            share = "Share not known"
            if total is not None and equity is not None and equity > 0:
                share = f"{percent(total / equity)} of the equity"
            address = None
            if link and title(name) == name:
                address = f"/trading/{account.mode}/strategy/{name}"
            amount = NOT_KNOWN if total is None else money(total, currency)
            found.append(
                Amount(title(name), amount, share, bar(None if total is None else abs(total), equity), address)
            )
        return found

    groups = [
        ("By strategy", "", bars(lambda p: p.strategy, strategy_title, link=True)),
        ("By symbol", "", bars(lambda p: p.symbol, str)),
    ]
    if config is not None:
        listing = config.execution.listing
        groups.append(
            (
                "By currency that the value depends on",
                "This is the currency of what is held. A fund can be paid in pounds and depend on the dollar.",
                bars(lambda p: listing(p.symbol).exposure_currency, str),
            )
        )
    return groups


def _where_note(positions: Positions, rate: Rate, currency: str) -> str:
    if positions.held is None:
        return f"The positions are not known. {positions.note}".strip()
    if not positions.held:
        return f"No open positions. {positions.note}"
    words = [positions.note, f"Amounts are in {currency}. A short position has a minus."]
    if positions.priced_at_cost:
        words.append(f"For {', '.join(positions.priced_at_cost)} no newer price is known, so the price paid counts.")
    if any(rate.convert(Decimal(1), position.currency, currency) is None for position in positions.held):
        words.append("No exchange rate is recorded, so some amounts are not known.")
    return " ".join(words)


# ── Over time ────────────────────────────────────────────────────────────


def _day_shares(account: Account, currency: str) -> list[tuple[date, float | None, Decimal, Decimal | None]]:
    series = read_equity(account, currency).portfolio
    if series is None:
        return []
    return [
        (
            row.day,
            None if row.capital is None or row.capital <= 0 else round(float(row.exposure / row.capital) * 100, 4),
            row.exposure,
            row.capital,
        )
        for row in series.rows
    ]


def shares_by_day(account: Account, currency: str) -> dict[str, object]:
    """The line of the chart "Over time"."""
    found = _day_shares(account, currency)
    return {
        "unit": "%",
        "days": [day.isoformat() for day, *_ in found],
        "lines": [{"name": _SHARE_NAME, "values": [share for _, share, *_ in found]}],
    }


def shares_table(account: Account, currency: str, page: int) -> tuple[list[str], list[list[str]], int, int]:
    """Columns, one page of rows (the newest days first), the number of the page and of pages."""
    rows = [
        [
            day_words(day),
            NOT_KNOWN if share is None else percent(share / 100),
            money(exposure, currency),
            NOT_KNOWN if equity is None else money(equity, currency),
        ]
        for day, share, exposure, equity in reversed(_day_shares(account, currency))
    ]
    pages = max(1, -(-len(rows) // _DAYS_PER_PAGE))
    number = min(max(page, 1), pages)
    part = rows[(number - 1) * _DAYS_PER_PAGE : number * _DAYS_PER_PAGE]
    return ["Day", "Share in positions", "In positions", "Equity"], part, number, pages

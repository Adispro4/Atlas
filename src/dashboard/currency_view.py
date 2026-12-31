"""What the Currency page of an account shows: what is used of each currency, and what would be needed.

It only reads. Here a position counts for the currency it is paid in, because
that money has to be there. Every amount stands in its own currency, whatever
the switch says.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from src.core.performance import paid_for_positions
from src.core.precision import to_execution_decimal
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard import activity
from src.dashboard.account_view import portfolio_of
from src.dashboard.backtest_shared import day_words
from src.dashboard.formatting import money, percent
from src.dashboard.money_view import (
    CURRENCY_WORDS,
    NOT_KNOWN,
    UNREADABLE,
    config_of,
    problem,
    read_cash,
    read_cash_by_day,
    read_positions,
    read_rate,
    strategy_title,
)
from src.dashboard.performance import read_equity
from src.dashboard.store import table_columns, table_rows


if TYPE_CHECKING:
    from datetime import datetime

    from src.core.config import SystemConfig
    from src.core.performance import Fill
    from src.dashboard.money_view import Cash, Positions, Rate
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = ["CurrencyPage", "amounts_by_day", "amounts_table", "chart_currencies", "currency_page"]

_NEW_YORK = ZoneInfo("America/New_York")
"""``session_date`` is the day there."""
_USUAL = ("GBP", "USD")
_SESSIONS = 60
_DAYS_PER_PAGE = 50


@dataclass(frozen=True)
class Now:
    """One currency at this moment."""

    currency: str
    words: str
    cash: str
    cash_label: str
    positions: str
    note: str | None


@dataclass(frozen=True)
class StrategyRow:
    name: str
    linked: bool
    currency: str
    share: str
    positions: str
    note: str | None = None


@dataclass(frozen=True)
class Need:
    """One currency if every strategy used its whole share."""

    currency: str
    words: str
    needed: str
    there: str
    result_label: str
    result: str
    sentence: str | None
    most: str


@dataclass(frozen=True)
class CurrencyPage:
    account: Account
    now: list[Now]
    cash_note: str
    positions_note: str
    strategies: list[StrategyRow]
    strategy_note: str | None
    needs: list[Need]
    need_note: str | None
    left_out: list[str]
    rate: str | None
    rate_at: datetime | None
    problems: tuple[str, ...]


def words_of(currency: str) -> str:
    return CURRENCY_WORDS.get(currency, currency)


def currency_page(dashboard: Dashboard, mode: str) -> CurrencyPage:
    process = dashboard.trading[mode]
    account = process.account
    view = process.look()
    config, config_problem = config_of(account)
    positions = read_positions(account, view)
    cash = read_cash(account, view)
    rate = read_rate(account)
    currencies = _currencies(cash, positions)

    weights, weight_note = _weights(dashboard, account, config)
    symbols, release_problems = _symbols(account, weights, positions)
    rows = _strategy_rows(config, weights, symbols, positions, rate, account)
    needs, need_note, left_out, book_problems = _needs(account, config, weights, symbols, positions, cash, rate)
    return CurrencyPage(
        account=account,
        now=_now(currencies, cash, positions),
        cash_note=cash.note,
        positions_note=_positions_note(positions),
        strategies=rows,
        strategy_note=weight_note if weight_note else None if rows else "No strategy has a share of the account.",
        needs=needs,
        need_note=weight_note or need_note,
        left_out=left_out,
        rate=None if rate.dollars is None else f"1 pound is {rate.dollars:.4f} dollars",
        rate_at=rate.as_of,
        problems=tuple(
            dict.fromkeys(
                [
                    *filter(None, [config_problem, rate.problem]),
                    *positions.problems,
                    *cash.problems,
                    *release_problems,
                    *book_problems,
                ]
            )
        ),
    )


def _currencies(cash: Cash, positions: Positions) -> list[str]:
    found = {*(cash.amounts or {}), *(position.currency for position in positions.held or ())}
    return [*_USUAL, *sorted(found - set(_USUAL))]


def _paid(positions: Positions, currency: str, strategy: str | None = None) -> Decimal:
    """The absolute value of the positions paid in *currency*."""
    return sum(
        (
            abs(position.value)
            for position in positions.held or ()
            if position.currency == currency and strategy in (None, position.strategy)
        ),
        Decimal(0),
    )


def _positions_note(positions: Positions) -> str:
    if positions.held is None:
        return f"The positions are not known. {positions.note}".strip()
    words = [positions.note]
    if positions.priced_at_cost:
        words.append(f"For {', '.join(positions.priced_at_cost)} no newer price is known, so the price paid counts.")
    if any(position.quantity < 0 for position in positions.held):
        words.append("A short position counts with its full value here.")
    return " ".join(words)


def _now(currencies: list[str], cash: Cash, positions: Positions) -> list[Now]:
    found = []
    for currency in currencies:
        amount = cash.of(currency)
        label, shown, note = "Cash at IBKR", NOT_KNOWN, None
        if amount is not None:
            shown = money(amount, currency)
            if amount < 0:
                label, shown = "IBKR lends you", money(-amount, currency)
                note = "A loan from IBKR costs interest."
            elif cash.amounts is not None and currency not in cash.amounts:
                note = f"IBKR lists no cash in {words_of(currency)}."
        held = NOT_KNOWN if positions.held is None else money(_paid(positions, currency), currency)
        found.append(Now(currency, words_of(currency), shown, label, held, note))
    return found


# ── Strategies and their currencies ──────────────────────────────────────


def _weights(
    dashboard: Dashboard, account: Account, config: SystemConfig | None
) -> tuple[dict[str, Decimal], str | None]:
    """The share of each strategy, in the order of the portfolio, or why it is not known."""
    if account.portfolio_file is None:
        if config is None:
            return {}, "The shares of the strategies are not known, because the settings cannot be read."
        found = dict(config.capital.strategy_weights)
    else:
        portfolio, note = portfolio_of(dashboard, account.mode)
        if portfolio is None:
            return {}, f"The shares of the strategies are not known. {note}"
        found = {name: entry.weight for name, entry in portfolio.portfolio.strategies.items()}
    if account.mode == "live" and config is not None:
        found = {name: _traded(account, config, name, weight) for name, weight in found.items()}
    return {name: to_execution_decimal(weight) for name, weight in found.items()}, None


def _traded(account: Account, config: SystemConfig, name: str, weight: float) -> float:
    """What a live release really trades (R81). The full *weight* if its release cannot be read."""
    try:
        release = ReleaseStore.for_mode(account.releases_db, account.mode).get(name)
    except (ReleaseError, OSError):
        return weight  # ``_symbols`` says why the release cannot be read
    traded = config.traded_weight(name, release.release_id)
    return weight if traded is None else traded


def _symbols(
    account: Account, weights: dict[str, Decimal], positions: Positions
) -> tuple[dict[str, set[str]], list[str]]:
    """What each strategy trades: the symbols of its release, and what it holds."""
    store = ReleaseStore.for_mode(account.releases_db, account.mode)
    found: dict[str, set[str]] = {}
    problems = []
    for name in dict.fromkeys([*weights, *(position.strategy for position in positions.held or ())]):
        symbols = {position.symbol for position in positions.held or () if position.strategy == name}
        if name in weights:
            try:
                symbols |= set(store.get(name).form.symbols)
            except (ReleaseError, OSError) as exc:
                problems.append(f"What {name} trades is not known from its release: {exc}.")
        found[name] = symbols
    return found, problems


def _paid_in(config: SystemConfig, symbols: set[str]) -> list[str]:
    return sorted({config.execution.listing(symbol).currency for symbol in symbols})


def _equity_in_base(account: Account, config: SystemConfig) -> tuple[Decimal | None, list[str]]:
    book = read_equity(account, config.risk.base_currency)
    series = book.portfolio
    equity = None if series is None else series.newest.capital
    return (equity if equity is not None and equity > 0 else None), list(book.problems)


def _strategy_rows(
    config: SystemConfig | None,
    weights: dict[str, Decimal],
    symbols: dict[str, set[str]],
    positions: Positions,
    rate: Rate,
    account: Account,
) -> list[StrategyRow]:
    if config is None:
        return []
    base = config.risk.base_currency
    equity, _ = _equity_in_base(account, config)
    rows = []
    for name, traded in symbols.items():
        paid = _paid_in(config, traded)
        title = strategy_title(name)
        linked = title == name
        weight = weights.get(name)

        def held(currency: str, strategy: str = name) -> str:
            return NOT_KNOWN if positions.held is None else money(_paid(positions, currency, strategy), currency)

        if not paid:
            share = "Not in the portfolio" if weight is None else percent(weight)
            rows.append(StrategyRow(title, linked, NOT_KNOWN, share, NOT_KNOWN))
            continue
        for currency in paid:
            note = None
            if weight is None:
                share = "Not in the portfolio"
            elif len(paid) > 1:
                share = "either"
                note = f"It may put its whole share of {percent(weight)} into either currency."
            else:
                amount = None if equity is None else rate.convert(weight * equity, base, currency)
                share = percent(weight) if amount is None else money(amount, currency)
                if amount is not None:
                    note = f"{percent(weight)} of the equity."
                else:
                    note = "The amount is not known: the equity or the exchange rate is not recorded."
            rows.append(StrategyRow(title, linked, words_of(currency), share, held(currency), note))
    return rows


# ── If every strategy used its whole share ───────────────────────────────


def _needs(
    account: Account,
    config: SystemConfig | None,
    weights: dict[str, Decimal],
    symbols: dict[str, set[str]],
    positions: Positions,
    cash: Cash,
    rate: Rate,
) -> tuple[list[Need], str | None, list[str], list[str]]:
    """For each currency what would be needed and what is there, a note, and who is left out."""
    if config is None:
        return [], "This cannot be worked out, because the settings cannot be read.", [], []
    if not weights:
        return [], "No strategy has a share of the account, so nothing would be needed.", [], []
    base = config.risk.base_currency
    equity, problems = _equity_in_base(account, config)
    counted, left_out = _counted(config, weights, symbols)
    used, used_days, used_problem = _most_in_use(account)
    problems += [used_problem] if used_problem else []
    needs = []
    paid_currencies = {*counted.values()}
    for currency in [*_USUAL, *sorted(paid_currencies - set(_USUAL))]:
        shares = [weights[name] for name, paid in counted.items() if paid == currency]
        needed = Decimal(0) if not shares else None
        if shares and equity is not None:
            needed = rate.convert(sum(shares, Decimal(0)) * equity, base, currency)
        there = None
        amount = cash.of(currency)
        if amount is not None and positions.held is not None:
            there = amount + sum(
                (p.value for p in positions.held if p.currency == currency and p.strategy in counted), Decimal(0)
            )
        label, result, sentence = "Left over", NOT_KNOWN, None
        if needed is not None and there is not None:
            difference = there - needed
            if difference < 0:
                label, result = "Missing", money(-difference, currency)
                sentence = _short(-difference, currency, rate)
            else:
                result = money(difference, currency)
        most = NOT_KNOWN if used is None else money(used.get(currency, Decimal(0)), currency)
        needs.append(
            Need(
                currency=currency,
                words=words_of(currency),
                needed=NOT_KNOWN if needed is None else money(needed, currency),
                there=NOT_KNOWN if there is None else money(there, currency),
                result_label=label,
                result=result,
                sentence=sentence,
                most=most,
            )
        )
    note = (
        f"Strategies seldom use their whole share at once. The most in use is that of one day of the last "
        f"{used_days} recorded sessions, at the price paid, of all strategies together."
        if used_days
        else "Strategies seldom use their whole share at once. No session is recorded yet to say how much they used."
    )
    return needs, note, left_out, problems


def _counted(
    config: SystemConfig, weights: dict[str, Decimal], symbols: dict[str, set[str]]
) -> tuple[dict[str, str], list[str]]:
    """The currency of each strategy whose share counts in the sums, and why the others are left out."""
    counted: dict[str, str] = {}
    left_out = []
    for name, traded in symbols.items():
        paid = _paid_in(config, traded)
        if name in weights and len(paid) == 1:
            counted[name] = paid[0]
        elif len(paid) > 1:
            left_out.append(f"{strategy_title(name)} can use either currency.")
        elif name in weights:
            left_out.append(f"It is not known which currency {name} pays in.")
        else:
            left_out.append(f"{strategy_title(name)} has no share in the portfolio.")
    return counted, left_out


def _short(missing: Decimal, currency: str, rate: Rate) -> str:
    sentence = f"{words_of(currency).capitalize()} are short by {money(missing, currency)}."
    other = next((code for code in _USUAL if code != currency), None)
    converted = None if other is None or currency not in _USUAL else rate.convert(missing, currency, other)
    if converted is None:
        return f"{sentence} What that is in the other currency is not known, because no exchange rate is recorded."
    return f"{sentence} That is {money(converted, other or '')} at the newest rate."


# ── Over time ────────────────────────────────────────────────────────────


def _sessions(account: Account, cash: dict[date, dict[str, Decimal]]) -> list[date]:
    """The days that are recorded, oldest first. Raises ``UNREADABLE``."""
    path = account.audit_db
    found = set(cash)
    if table_columns(path, "portfolio_equity"):
        rows = table_rows(path, "portfolio_equity", "SELECT DISTINCT session_date FROM portfolio_equity")
        found |= {_date(row[0]) for row in rows}
    return sorted(found)


def _date(value: object) -> date:
    return date.fromisoformat(str(value))


def _books(account: Account) -> list[list[Fill]] | None:
    """The fills of each strategy, ``None`` if no trades are recorded at all. Raises ``UNREADABLE``."""
    path = account.state_db
    if not table_columns(path, "strategy_trades"):
        return None
    names = table_rows(path, "strategy_trades", "SELECT DISTINCT strategy_name FROM strategy_trades")

    def day_of(_symbol: str, moment: datetime) -> date:
        return moment.astimezone(_NEW_YORK).date()

    return [activity.read_fills(account, str(row[0]), "GBP", day_of) for row in names]


@dataclass(frozen=True)
class _History:
    days: list[date]
    positions: list[dict[str, Decimal]] | None
    cash: dict[date, dict[str, Decimal]]
    problems: tuple[str, ...]


def _history(account: Account) -> _History:
    problems = []
    cash: dict[date, dict[str, Decimal]] = {}
    days: list[date] = []
    positions = None
    try:
        cash = read_cash_by_day(account)
        days = _sessions(account, cash)
    except UNREADABLE as exc:
        problems.append(problem(account.audit_db.name, exc))
    try:
        books = _books(account)
        if books is not None:
            positions = paid_for_positions(books, days)
    except UNREADABLE as exc:
        problems.append(problem(account.state_db.name, exc))
    return _History(days, positions, cash, tuple(problems))


def _most_in_use(account: Account) -> tuple[dict[str, Decimal] | None, int, str | None]:
    """By currency the most that was in positions on one of the last 60 sessions, and how many there are."""
    history = _history(account)
    failed = history.problems[0] if history.problems else None
    if history.positions is None or not history.days:
        return None, 0, failed
    most: dict[str, Decimal] = {}
    recent = history.positions[-_SESSIONS:]
    for day in recent:
        for currency, amount in day.items():
            most[currency] = max(most.get(currency, Decimal(0)), amount)
    return most, len(recent), failed


def chart_currencies(account: Account) -> list[str]:
    """Pounds, dollars, and every other currency that cash or a trade was recorded in."""
    history = _history(account)
    found = {currency for day in history.cash.values() for currency in day}
    found |= {currency for day in history.positions or [] for currency in day}
    return [*_USUAL, *sorted(found - set(_USUAL))]


def _series(history: _History, currency: str) -> list[tuple[date, Decimal | None, Decimal | None]]:
    """Day, in positions at the price paid, and cash."""
    held = history.positions
    return [
        (
            day,
            None if held is None else held[number].get(currency, Decimal(0)),
            None if day not in history.cash else history.cash[day].get(currency, Decimal(0)),
        )
        for number, day in enumerate(history.days)
    ]


def amounts_by_day(account: Account, currency: str) -> dict[str, object]:
    """The two lines of the chart of one currency."""
    found = _series(_history(account), currency)

    def values(column: int) -> list[float | None]:
        return [None if row[column] is None else round(float(row[column]), 2) for row in found]  # type: ignore[arg-type]

    return {
        "unit": currency,
        "days": [day.isoformat() for day, _, _ in found],
        "lines": [
            {"name": "In positions, at the price paid", "values": values(1)},
            {"name": "Cash", "values": values(2)},
        ],
    }


def amounts_table(account: Account, currency: str, page: int) -> tuple[list[str], list[list[str]], int, int]:
    """Columns, one page of rows (the newest days first), the number of the page and of pages."""
    history = _history(account)
    rows = [
        [
            day_words(day),
            NOT_KNOWN if positions is None else money(positions, currency),
            NOT_KNOWN if cash is None else money(cash, currency),
        ]
        for day, positions, cash in reversed(_series(history, currency))
    ]
    pages = max(1, -(-len(rows) // _DAYS_PER_PAGE))
    number = min(max(page, 1), pages)
    part = rows[(number - 1) * _DAYS_PER_PAGE : number * _DAYS_PER_PAGE]
    return ["Day", "In positions", "Cash"], part, number, pages

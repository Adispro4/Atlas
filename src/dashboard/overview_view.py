"""What the Overview shows of the money of an account: figures, signals, curves, capital and positions.

Distances to the limits are in the base currency of the account, because
``live.py`` acts on those figures. All else is in the currency of the switch.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.errors import ConfigurationError
from src.core.precision import to_execution_decimal
from src.dashboard import activity, figures
from src.dashboard.backtest_shared import day_words
from src.dashboard.formatting import NONE, age_in_words, money, percent
from src.dashboard.performance import measures, read_equity, read_session, today
from src.dashboard.settings import check_account
from src.dashboard.store import read_holdings


if TYPE_CHECKING:
    from src.core.config import RiskConfig
    from src.dashboard.performance import EquityBook, Series, SessionFacts
    from src.dashboard.settings import Account
    from src.dashboard.store import Holdings, StoredPosition


__all__: list[str] = [
    "AccountFigures",
    "AccountMoney",
    "Distance",
    "PositionRow",
    "account_curves",
    "account_figures",
    "account_money",
    "equity_table",
    "loss_distances",
    "position_rows",
]

_NOT_KNOWN = "Not known"
_DAYS_PER_PAGE = 50

type Figure = tuple[str, str, str | None]
"""Label, value and note."""


@dataclass(frozen=True)
class AccountFigures:
    """The figures below the equity, and the signals of the newest day."""

    figures: list[Figure]
    missing: str | None
    signals: activity.SignalsDay | None
    signals_day: str | None
    problems: tuple[str, ...]


@dataclass(frozen=True)
class Distance:
    """How far the account is from the daily loss limit or the kill switch, in its base currency."""

    label: str
    words: str
    """What is left, as the Overview says it."""
    note: str | None
    used: Decimal | None = None
    limit: Decimal | None = None
    left: Decimal | None = None


@dataclass(frozen=True)
class Share:
    """What one strategy works with. ``allocated`` and ``used`` are parts of 100 for its bars."""

    name: str
    allocated: str
    in_use: str
    cash: str
    allocated_bar: float
    in_use_bar: float


@dataclass(frozen=True)
class PositionRow:
    strategy: str
    symbol: str
    quantity: str
    side: str
    price: str
    """In the currency of the listing."""
    stops: str
    targets: str
    profit: str


@dataclass(frozen=True)
class AccountMoney:
    """The use of the capital and the open positions."""

    day: str | None
    total: list[Figure]
    shares: list[Share] = field(default_factory=list)
    positions: list[PositionRow] = field(default_factory=list)
    positions_note: str | None = None
    problems: tuple[str, ...] = ()


def account_figures(account: Account, currency: str, *, current: bool) -> AccountFigures:
    """*current* says whether a trading process writes the figures now."""
    book = read_equity(account, currency)
    risk, risk_problem = _risk(account)
    session = read_session(account)
    distances = loss_distances(account, book, risk, session, current=current)
    found = [*_result_figures(book, risk), *((found.label, found.words, found.note) for found in distances)]
    problems = [*book.problems, *filter(None, (session.problem, risk_problem))]
    signals = None
    try:
        signals = activity.read_signals_day(account)
    except activity.UNREADABLE as exc:
        problems.append(f"{account.audit_db.name} cannot be read: {exc}")
    return AccountFigures(
        figures=found,
        missing=None if book.portfolio is None else figures.missing_words(measures(book.portfolio).missing_weekdays),
        signals=signals,
        signals_day=None if signals is None else figures.when(signals.day),
        problems=tuple(dict.fromkeys(problems)),
    )


def _risk(account: Account) -> tuple[RiskConfig | None, str | None]:
    try:
        return check_account(account.config_path).risk, None
    except ConfigurationError as exc:
        return None, f"The limits cannot be shown. {exc}"


def _result_figures(book: EquityBook, risk: RiskConfig | None) -> list[Figure]:
    series = book.portfolio
    if series is None:
        note = f"No amounts in {book.currency} are recorded"
        return [(label, NONE, note) for label in ("Profit of the day", "Drawdown", "Sharpe ratio", "Capital in use")]
    found = measures(series)
    level = "" if risk is None else f" The kill switch acts at {risk.kill_switch_max_drawdown_pct:g}%."
    profit = figures.signed_money(found.profit_day, book.currency)
    if found.return_day is not None:
        profit = f"{profit} ({figures.signed_share(found.return_day)})"
    since = f"Since the start: {figures.sharpe_words(found.sharpe_all)}. From the daily returns of the last 60 days."
    newest = series.newest
    used = None
    if newest.capital is not None and newest.capital > 0:
        used = float(newest.exposure / newest.capital)
    return [
        (f"Profit {figures.when(found.day)}", profit, None),
        ("Drawdown", figures.fall_words(found.drawdown), f"Below the highest value so far.{level}"),
        ("Sharpe ratio", figures.sharpe_words(found.sharpe_recent), since),
        (
            "Capital in use",
            percent(used),
            f"{money(newest.exposure, book.currency)} of {money(newest.capital, book.currency)}",
        ),
    ]


def loss_distances(
    account: Account,
    book: EquityBook,
    risk: RiskConfig | None,
    session: SessionFacts,
    *,
    current: bool,
) -> tuple[Distance, Distance]:
    """The daily loss limit and the kill switch, as ``live.py`` judges them."""
    daily, kill = "To the daily loss limit", "To the kill switch"
    if risk is None:
        return Distance(daily, _NOT_KNOWN, None), Distance(kill, _NOT_KNOWN, None)
    base = risk.base_currency
    series = book.portfolio if book.currency == base else read_equity(account, base).portfolio
    if series is None or session.base_currency not in (None, base) or series.newest.capital is None:
        reason = f"Nothing is recorded in {base}, the currency of the account"
        return Distance(daily, _NOT_KNOWN, reason), Distance(kill, _NOT_KNOWN, reason)
    equity = series.newest.capital
    old = "" if current else f" As last recorded, {figures.when(series.newest.day)}."
    return (
        _daily_distance(daily, risk, session, series, equity, old),
        _kill_distance(kill, risk, session, equity, old),
    )


def _daily_distance(
    label: str, risk: RiskConfig, session: SessionFacts, series: Series, equity: Decimal, old: str
) -> Distance:
    base = risk.base_currency
    now = today()
    limit = to_execution_decimal(risk.daily_loss_limit)
    if session.halt_day == now:
        return Distance(label, "Reached", "Nothing opens until the next session.", limit=limit, left=Decimal(0))
    if session.start_equity is None or session.session_day != now or series.newest.day != now:
        reason = "The value at the start of today is recorded when the first market opens."
        return Distance(label, _NOT_KNOWN, reason, limit=limit)
    lost = session.start_equity - equity
    left = limit - lost
    note = f"Limit: a loss of {money(limit, base)} in a day. Counted in {base}, the currency of the account.{old}"
    words = money(left, base) if left > 0 else "Reached"
    return Distance(label, words, note, used=max(lost, Decimal(0)), limit=limit, left=left)


def _kill_distance(label: str, risk: RiskConfig, session: SessionFacts, equity: Decimal, old: str) -> Distance:
    base = risk.base_currency
    mark = session.high_water_mark
    if mark is None or mark <= 0:
        return Distance(label, _NOT_KNOWN, "The highest value is recorded while Atlas runs.")
    pct = to_execution_decimal(risk.kill_switch_max_drawdown_pct)
    level = mark * (1 - pct / 100)
    left = equity - level
    note = (
        f"Acts at {money(level, base)}, {risk.kill_switch_max_drawdown_pct:g}% below the highest value of "
        f"{money(mark, base)}. Counted in {base}, the currency of the account.{old}"
    )
    words = money(left, base) if left > 0 else "Reached"
    return Distance(label, words, note, used=max(mark - equity, Decimal(0)), limit=mark - level, left=left)


# ── Capital and positions ────────────────────────────────────────────────


def account_money(account: Account, currency: str, *, current: bool) -> AccountMoney:
    book = read_equity(account, currency)
    holdings = read_holdings(account)
    series = book.portfolio
    positions = position_rows(holdings.positions, holdings, book)
    count = "1 open position" if len(positions) == 1 else f"{len(positions)} open positions"
    note = count
    if holdings.heartbeat is not None:
        seen = age_in_words(holdings.heartbeat)
        note = f"{count}. " + (f"Recorded {seen}" if current else f"As of {seen}")
    problems = tuple(dict.fromkeys([*book.problems, *holdings.problems]))
    if series is None:
        return AccountMoney(None, [], positions=positions, positions_note=note, problems=problems)
    newest = series.newest
    equity = newest.capital
    total: list[Figure] = [
        ("Value of the account", money(equity, currency), None),
        ("In positions", money(newest.exposure, currency), None),
        ("Cash", money(None if equity is None else equity - newest.exposure, currency), None),
    ]
    return AccountMoney(
        day_words(newest.day), total, _shares(book, currency), positions, positions_note=note, problems=problems
    )


def _shares(book: EquityBook, currency: str) -> list[Share]:
    """By strategy, as of the newest day of the account. Bars are parts of what was allocated in all."""
    assert book.portfolio is not None
    day, equity = book.portfolio.newest.day, book.portfolio.newest.capital
    found = []
    for name, series in book.strategies.items():
        row = series.newest
        if row.day != day or (not row.capital and not row.exposure):
            continue
        allocated = row.capital
        whole = equity if equity is not None and equity > 0 else None
        found.append(
            Share(
                name=name,
                allocated=money(allocated, currency),
                in_use=money(row.exposure, currency),
                cash=money(None if allocated is None else allocated - row.exposure, currency),
                allocated_bar=_bar(allocated, whole),
                in_use_bar=_bar(row.exposure, whole),
            )
        )
    return found


def _bar(amount: Decimal | None, whole: Decimal | None) -> float:
    if amount is None or whole is None:
        return 0.0
    return round(min(max(float(amount / whole) * 100, 0.0), 100.0), 2)


def position_rows(positions: tuple[StoredPosition, ...], holdings: Holdings, book: EquityBook) -> list[PositionRow]:
    """With the stops and targets that wait at IBKR for each.

    Atlas stores the open profit for each strategy, not for each position, so it
    is shown for a strategy that holds one symbol only.
    """
    held: dict[str, int] = {}
    for position in holdings.positions:
        held[position.strategy_name] = held.get(position.strategy_name, 0) + 1
    found = []
    for position in positions:
        protect = [
            order
            for order in holdings.orders
            if order.protects
            and (order.strategy_name, order.symbol) == (position.strategy_name, position.symbol)
            and order.price is not None
        ]
        stops = [order.price for order in protect if order.order_type.startswith("STP")]
        targets = [order.price for order in protect if order.order_type == "LMT"]
        series = book.strategies.get(position.strategy_name)
        open_profit = None if series is None else series.newest.open_profit
        if held[position.strategy_name] > 1:
            profit = "In the total of the strategy"
        else:
            profit = figures.signed_money(open_profit, book.currency)
        quantity = Decimal(str(position.quantity))
        found.append(
            PositionRow(
                strategy=position.strategy_name,
                symbol=position.symbol,
                quantity=f"{abs(quantity).normalize():f}",
                side="short" if quantity < 0 else "long",
                price=money(position.avg_entry_price, position.currency),
                stops=_prices(stops, position.currency),
                targets=_prices(targets, position.currency),
                profit=profit,
            )
        )
    return found


def _prices(found: list[float | None], currency: str) -> str:
    return ", ".join(money(price, currency) for price in found if price is not None) or NONE


# ── Curves and their table ───────────────────────────────────────────────


def account_curves(account: Account, currency: str) -> dict[str, object]:
    """The account and every strategy that has a record, in the shape of the curves of a backtest."""
    book = read_equity(account, currency)
    days = [] if book.portfolio is None else book.portfolio.days
    # In the order in which they started, so that each keeps its colour when another is added.
    names = sorted(book.strategies, key=lambda name: (book.strategies[name].rows[0].day, name))
    holding = {position.strategy_name for position in read_holdings(account).positions}
    risk, _problem = _risk(account)
    limit = None
    if risk is not None and risk.base_currency == currency:
        limit = -float(risk.kill_switch_max_drawdown_pct)
    return {
        "currency": currency,
        "days": [day.isoformat() for day in days],
        "portfolio": None if book.portfolio is None else figures.curve_line("Account", days, book.portfolio),
        "strategies": [figures.curve_line(name, days, book.strategies[name]) for name in names],
        "holding": {},
        "held": [name for name in names if name in holding],
        "limit": limit,
    }


def equity_table(account: Account, currency: str, page: int) -> tuple[list[str], list[list[str]], int, int]:
    """Columns, one page of rows (the newest days first), the number of the page and of pages."""
    book = read_equity(account, currency)
    if book.portfolio is None:
        return [], [], 1, 1
    days = book.portfolio.days
    names = sorted(book.strategies)
    account_line = figures.curve_line("Account", days, book.portfolio)
    lines = [figures.curve_line(name, days, book.strategies[name]) for name in names]
    rows = [
        [
            day_words(day),
            money(row.capital, currency),
            _cell(account_line, "return", index),
            _cell(account_line, "drawdown", index),
            *(_cell(line, "return", index) for line in lines),
        ]
        for index, (day, row) in enumerate(zip(days, book.portfolio.rows, strict=True))
    ]
    pages = max(1, -(-len(rows) // _DAYS_PER_PAGE))
    number = min(max(page, 1), pages)
    rows.reverse()
    part = rows[(number - 1) * _DAYS_PER_PAGE : number * _DAYS_PER_PAGE]
    return ["Day", "Account", "Return", "Drawdown", *(f"Return of {name}" for name in names)], part, number, pages


def _cell(line: dict[str, object], key: str, index: int) -> str:
    values = line[key]
    assert isinstance(values, list)
    value = values[index]
    return NONE if value is None else percent(value / 100)

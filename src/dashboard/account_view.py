"""What the trading page of an account and its kill switch page show.

It only reads: the trading process (through ``TradingProcess.look()``), the
databases (through ``store.py``), the portfolio file and the releases. Each part
that cannot be read gives a sentence about it, and the others are still shown.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.const import ORPHAN_STRATEGY_NAME
from src.core.errors import ConfigurationError
from src.core.markets import MARKETS, US
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard import formatting
from src.dashboard.figures import strategy_figures
from src.dashboard.live_start import live_start
from src.dashboard.performance import read_equity
from src.dashboard.settings import check_account
from src.dashboard.store import file_facts, read_drift, read_holdings
from src.dashboard.trading_process import ProcessState


if TYPE_CHECKING:
    from pathlib import Path

    from markupsafe import Markup

    from src.core.config import SystemConfig
    from src.core.live_api import LiveState, PositionCheck, StrategyStatus
    from src.core.portfolio import PortfolioEntry
    from src.core.releases import Release
    from src.dashboard.portfolio_file import PortfolioView
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account
    from src.dashboard.store import Holdings, StoredStrategy, UnpricedTrade
    from src.dashboard.trading_process import ProcessView


__all__: list[str] = [
    "AccountPage",
    "Entry",
    "Holding",
    "KillPage",
    "account_page",
    "blocked_reason",
    "default_weight",
    "kill_page",
    "number",
    "portfolio_of",
    "release_of",
    "start_sentence",
    "stored_entry",
    "title_of",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_SHUTDOWN_PAUSE = "graceful_shutdown"
"""The reason that ``live.py`` stores when its orderly end paused a strategy, which goes on at the next start."""
_MOST_DEFAULT = Decimal("0.10")
_NO_SIGN = timedelta(seconds=60)
_STATE_WORDS = {
    "active": "Active",
    "paused": "Paused",
    "isolated": "Stopped after an error",
    "disabled": "Stopped after repeated errors",
    "not_started": "Not started yet",
    "refused": "Not trading",
    "no_strategy": "Belongs to no strategy",
}
_STOPPED_AFTER_ERRORS = ("isolated", "disabled")
_OCCASIONS = {"start": "at the start", "reconnection": "after a lost connection", "running": "while running"}
_RESULTS = {
    "agreed": "Atlas and IBKR agreed.",
    "taken over": "They differed. Atlas took over the figures of IBKR.",
    "not settled": "They differed, and it could not be settled.",
}


def title_of(account: Account) -> str:
    """Such as "Paper trading"."""
    return f"{account.label.capitalize()} trading"


def number(value: float | Decimal | str) -> str:
    """A quantity without needless digits."""
    return f"{Decimal(str(value)).normalize():f}"


@dataclass(frozen=True)
class Holding:
    """What a strategy holds of one symbol."""

    symbol: str
    quantity: str
    """Without its sign."""
    side: str
    price: str
    """The average entry price with its currency."""


@dataclass(frozen=True)
class ReleaseFacts:
    """The release that a name stands for."""

    release_id: str
    day: str | None
    run_id: str
    strategy: str
    symbols: tuple[str, ...]
    level: str
    kind: str


@dataclass
class Entry:
    """One strategy on the trading page."""

    name: str
    state: str
    reason: str | None = None
    since: datetime | None = None
    notes: list[str] = field(default_factory=list)
    in_portfolio: bool = False
    weight: str | None = None
    symbols: tuple[str, ...] = ()
    holdings: list[Holding] = field(default_factory=list)
    entry_orders: int = 0
    release: ReleaseFacts | None = None
    release_problem: str | None = None
    no_entries: str | None = None
    times_stopped: int = 0
    can_pause: bool = False
    can_resume: bool = False
    can_reduce: bool = False
    drift_rule: str | None = None
    """What follows if it falls further than its backtest makes likely. Only for one in the portfolio."""
    half_size: bool = False
    start_size: str | None = None
    """In the live account: what it trades while it has not its full weight (R81)."""
    full_offered: bool = False
    """Enough live trades match, so the operator may confirm the full weight."""
    figures: list[tuple[str, str, str | None]] = field(default_factory=list)

    @property
    def orphan(self) -> bool:
        return self.name == ORPHAN_STRATEGY_NAME

    @property
    def title(self) -> str:
        return "Belongs to no strategy" if self.orphan else self.name

    @property
    def state_words(self) -> str:
        return _STATE_WORDS.get(self.state, self.state)

    @property
    def holds(self) -> bool:
        return bool(self.holdings or self.entry_orders)


@dataclass(frozen=True)
class Offer:
    """A release that is not in the portfolio."""

    name: str
    release: ReleaseFacts | None
    problem: str | None = None


@dataclass(frozen=True)
class AccountPage:
    """Everything on the trading page of an account."""

    account: Account
    view: ProcessView
    halted: bool
    """The kill switch file exists."""
    start_blocked: str | None
    stop_blocked: str | None
    commands_blocked: str | None
    """Why pause, resume, close and reduce are not possible now."""
    connection: str | None
    connected_since: datetime | None
    next_runs: list[tuple[str, Markup | str]]
    daily_halt: str
    changes: list[str]
    apply_blocked: str | None
    check: list[str]
    check_at: datetime | None
    difference: list[str]
    difference_at: datetime | None
    unpriced: list[UnpricedTrade]
    price_command: str
    portfolio_stamp: str | None
    portfolio_note: str | None
    """Why the portfolio cannot be shown or changed."""
    weights: str | None
    default_weight: str | None
    entries: list[Entry]
    offers: list[Offer]
    offers_note: str | None
    problems: tuple[str, ...]
    start_share: str | None = None
    """In percent, what the live account starts a new release with. ``None`` in another account."""
    matching_trades: str | None = None


def blocked_reason(view: ProcessView) -> str | None:
    """Why a command that the trading process carries out is not possible now, or ``None``."""
    if view.state is ProcessState.CLOSING:
        return "The kill switch is closing all positions, so nothing else can be changed."
    if view.live is not None:
        return None
    if view.running is False:
        return "Atlas is not running."
    if view.state is ProcessState.SILENT:
        return "Atlas does not respond."
    return "Atlas does not take commands at this moment."


def portfolio_of(dashboard: Dashboard, mode: str) -> tuple[PortfolioView | None, str | None]:
    """The portfolio file of an account, or why it cannot be shown."""
    file = dashboard.portfolios.get(mode)
    if file is None:
        return None, "The strategies of this account are set in its config file, which the dashboard does not write."
    try:
        return file.read(), None
    except ConfigurationError as exc:
        return None, f"The portfolio file cannot be read. {exc}"


def release_of(store: ReleaseStore, name: str) -> tuple[ReleaseFacts | None, str | None]:
    """The release in use under *name*, or why there is none."""
    try:
        release = store.get(name)
    except (ReleaseError, OSError) as exc:
        text = str(exc)
        return None, f"{text[:1].upper()}{text[1:]}."
    return _facts(release), None


def default_weight(weights: list[float]) -> str | None:
    """What is offered for a new release, in percent: what is left up to 100%, at most 10%."""
    left = 1 - sum((Decimal(str(weight)) for weight in weights), Decimal(0))
    if left <= 0:
        return None
    return number(min(left, _MOST_DEFAULT) * 100)


_SHARE_WORDS = {
    Decimal("0.1"): "a tenth of its weight",
    Decimal("0.25"): "a quarter of its weight",
    Decimal("0.5"): "half of its weight",
    Decimal("0.75"): "three quarters of its weight",
}


def start_sentence(weight: float, share: float, needed: int, kind: str) -> str:
    """With what a release with this *weight* starts in the live account, in amounts (R81)."""
    if share >= 1:
        return f"It trades its full weight of {formatting.percent(weight)} from the start."
    exact = Decimal(str(share))
    part = _SHARE_WORDS.get(exact, f"{formatting.percent(exact)} of its weight")
    what = "rebalance" if kind == "universe" else "trade"
    until = f"{needed} live {what} matches" if needed == 1 else f"{needed} live {what}s match"
    return f"It starts with {formatting.percent(Decimal(str(weight)) * exact)}, {part}, until {until} its backtest."


def _live_config(account: Account) -> tuple[SystemConfig | None, str | None]:
    """The config of the live account, which says how large a strategy starts, or why it cannot be read."""
    if account.mode != "live":
        return None, None
    try:
        return check_account(account.config_path), None
    except ConfigurationError as exc:
        return None, f"With which size live strategies start cannot be shown, because the config cannot be read. {exc}"


def _add_start_sizes(
    account: Account, config: SystemConfig, store: ReleaseStore, entries: list[Entry], dashboard_db: Path
) -> None:
    """Say beside each live strategy what it trades before its full weight, and whether that one is offered."""
    for entry in entries:
        if not entry.in_portfolio or entry.release is None:
            continue
        try:
            release = store.get(entry.name)
            state = live_start(account, config, release, dashboard_db)
        except (ReleaseError, OSError, sqlite3.Error) as exc:
            logger.warning("The start size of %s is not known: %s", entry.name, exc, extra=_DOMAIN)
            entry.notes.append(f"With which size it trades cannot be told: {exc}")
            continue
        if state.full or state.traded >= state.weight:
            continue
        what = "rebalances" if release.form.kind == "universe" else "trades"
        words = (
            f"Trades {formatting.percent(state.traded)} of its {formatting.percent(state.weight)} weight at the "
            f"start: {state.trades} of {state.trades_needed} matching {what}."
        )
        count = f"{state.trades} of {state.trades_needed} live {what} match the backtest"
        if state.missing is not None and state.missing != count:
            reason = state.missing[:1].upper() + state.missing[1:]
            words += f" {reason.removesuffix('.')}."
            if "explanation" in state.missing:
                words += f" {SOLVE_WORDS}"
        entry.start_size, entry.full_offered = words, state.missing is None


SOLVE_WORDS = (
    "To end the block, write a note on the incident of the difference on the Incidents page and mark it as solved."
)


def account_page(dashboard: Dashboard, mode: str) -> AccountPage:
    """The trading page of the account of *mode*, which must be one of the dashboard."""
    process = dashboard.trading[mode]
    account = process.account
    view = process.look()
    live = view.live
    holdings = read_holdings(account)
    portfolio, portfolio_note = portfolio_of(dashboard, mode)
    store = ReleaseStore.for_mode(account.releases_db, account.mode)
    halted = _exists(account)
    running = view.running is not False

    start_blocked = None
    if halted:
        start_blocked = f"The kill switch has halted this account. Delete {account.kill_switch_file} by hand first."
    elif account.mode == "live" and not dashboard.settings.allow_live_start:
        start_blocked = (
            "Starting live trading from the dashboard is switched off. "
            "You can enable it with allow_live_start in config/dashboard.yaml."
        )
    elif running:
        start_blocked = "Atlas is running already."
    elif view.running is None:
        start_blocked = "Nobody can tell whether Atlas runs."
    stop_blocked = None
    if view.running is False:
        stop_blocked = "Atlas is not running."
    elif view.state is ProcessState.SILENT:
        stop_blocked = (
            "Atlas does not respond, so it cannot stop in an orderly way. The kill switch does not need its answer. "
            "Or end the process live.py in the Task Manager. Stops and targets stay at IBKR."
        )
    elif view.state is ProcessState.CLOSING:
        stop_blocked = "The kill switch is closing all positions, and ends Atlas after that."
    elif live is None:
        stop_blocked = "Atlas does not take commands at this moment."

    drift = read_drift(account)
    entries = _entries(portfolio, live, holdings, store, drift.halved)
    config, config_problem = _live_config(account)
    if config is not None:
        _add_start_sizes(account, config, store, entries, dashboard.settings.own_database)
    start_share = matching = None
    if config is not None:
        start_share = number(Decimal(str(config.promotion.live_start_share)) * 100)
        matching = str(config.promotion.live_matching_trades)
    currency = dashboard.setting("currency", "GBP")
    book = read_equity(account, currency)
    for entry in entries:
        entry.figures = strategy_figures(book.strategies.get(entry.name), currency)
    changes = _changes(account, view, portfolio, store)
    apply_blocked = None
    if live is not None and live.busy_until is not None:
        until = live.busy_until.astimezone(dashboard.settings.time_zone)
        apply_blocked = f"Trading is not interrupted around a morning run. Try again after {until:%H:%M}."

    weights = None if portfolio is None else [entry.weight for entry in portfolio.portfolio.strategies.values()]
    offers, offers_note = _offers(account, portfolio, store)
    check, check_at = _check_words(live.last_check if live else None)
    difference, difference_at = _check_words(live.last_difference if live else None)
    return AccountPage(
        account=account,
        view=view,
        halted=halted,
        start_blocked=start_blocked,
        stop_blocked=stop_blocked,
        commands_blocked=blocked_reason(view),
        connection=_connection_words(live),
        connected_since=live.connection.since if live else None,
        next_runs=_next_runs(dashboard, live),
        daily_halt=_halt_words(live, holdings),
        changes=changes,
        apply_blocked=apply_blocked,
        check=check,
        check_at=check_at,
        difference=difference,
        difference_at=difference_at,
        unpriced=list(holdings.unpriced),
        price_command=f"python live.py price --trade N --price P --config {account.config_path}",
        portfolio_stamp=None if portfolio is None else portfolio.stamp,
        portfolio_note=portfolio_note,
        weights=None if weights is None else formatting.percent(sum(Decimal(str(w)) for w in weights)),
        default_weight=None if weights is None else default_weight(weights),
        entries=entries,
        offers=offers,
        offers_note=offers_note,
        problems=tuple(
            dict.fromkeys([*holdings.problems, *filter(None, [drift.problem, config_problem]), *book.problems])
        ),
        start_share=start_share,
        matching_trades=matching,
    )


def _exists(account: Account) -> bool:
    try:
        return account.kill_switch_file.exists()
    except OSError:
        return False


def _facts(release: Release) -> ReleaseFacts:
    try:
        moment = datetime.fromisoformat(release.created_at)
        day = f"{moment.day} {moment:%b %Y}"
    except ValueError:
        day = None
    return ReleaseFacts(
        release_id=release.release_id,
        day=day,
        run_id=release.run_id,
        strategy=release.form.strategy,
        symbols=tuple(release.form.symbols),
        level=release.level,
        kind=release.form.kind,
    )


def _connection_words(live: LiveState | None) -> str | None:
    if live is None:
        return None
    if live.connection.connected:
        return "Connected to IBKR"
    problem = live.connection.problem
    return f"Not connected to IBKR. {problem}" if problem else "Not connected to IBKR"


def _next_runs(dashboard: Dashboard, live: LiveState | None) -> list[tuple[str, Markup | str]]:
    if live is None:
        return []
    markets = {market.city: market for market in MARKETS.values()}
    return [
        (run.city, formatting.local_time(run.at, dashboard.settings.time_zone, markets.get(run.city, US)))
        for run in live.next_runs
    ]


def _halt_words(live: LiveState | None, holdings: Holdings) -> str:
    if live is not None:
        if live.halted_today:
            return "The daily loss limit was reached. Nothing opens until the next session."
        return "The daily loss limit was not reached today."
    day = holdings.halted_on
    last = "" if day is None else f" It was last reached on {day.day} {day:%b %Y}."
    return f"Today's state is known only while Atlas runs.{last}"


def _changes(account: Account, view: ProcessView, portfolio: PortfolioView | None, store: ReleaseStore) -> list[str]:
    """Why a restart is needed, so that what the files say counts."""
    live = view.live
    if live is None or portfolio is None or account.portfolio_file is None:
        return []
    if view.state not in (ProcessState.RUNNING, ProcessState.NO_CONNECTION):
        return []
    found = []
    modified = file_facts(account.portfolio_file).modified
    if modified is not None and datetime.fromtimestamp(modified, UTC) > live.started_at:
        found.append("The portfolio file was changed after Atlas started.")
    wanted = portfolio.portfolio.strategies
    known = {strategy.name for strategy in live.strategies}
    if added := [name for name in wanted if name not in known]:
        found.append(f"Not started yet: {', '.join(added)}.")
    if gone := [s.name for s in live.strategies if s.release_id is not None and s.name not in wanted]:
        found.append(f"No longer in the portfolio: {', '.join(gone)}.")
    for strategy in live.strategies:
        if strategy.release_id is None or strategy.name not in wanted:
            continue
        try:
            newest = store.get_id(strategy.name)
        except (ReleaseError, OSError):
            continue  # said beside the strategy
        if newest != strategy.release_id:
            found.append(f"{strategy.name} has a newer release than the one that runs.")
    return found


def _check_words(check: PositionCheck | None) -> tuple[list[str], datetime | None]:
    if check is None:
        return [], None
    lines = [f"Done {_OCCASIONS[check.occasion]}. {_RESULTS[check.result]}"]
    for found in check.differences:
        shares = ", ".join(
            f"{'no strategy' if name == ORPHAN_STRATEGY_NAME else name} {share}" for name, share in found.shares.items()
        )
        text = f"{found.symbol}: Atlas had {found.atlas}, IBKR had {found.broker}."
        if shares:
            text += f" Changed for {shares}."
        if found.paused:
            text += f" Paused: {', '.join(found.paused)}."
        if not found.price_known:
            text += " IBKR did not report the price."
        elif found.price is not None:
            text += f" Price {found.price}."
        lines.append(text)
    if check.problem:
        lines.append(check.problem)
    return lines, check.at


def _held(symbol: str, quantity: float | str, price: float | str, currency: str) -> Holding:
    amount = Decimal(str(quantity))
    return Holding(
        symbol=symbol,
        quantity=number(abs(amount)),
        side="short" if amount < 0 else "long",
        price=formatting.money(Decimal(str(price)), currency),
    )


def _drift_words(entry: PortfolioEntry) -> str:
    if entry.drift_action == "alert":
        return "Drift check: asks you"
    pause = "" if entry.pause_at_fall_pct is None else f", pauses at {entry.pause_at_fall_pct:g}%"
    return f"Drift check: acts by itself{pause}"


def _entries(
    portfolio: PortfolioView | None,
    live: LiveState | None,
    holdings: Holdings,
    store: ReleaseStore,
    halved: frozenset[str],
) -> list[Entry]:
    """The strategies in the order of the portfolio file, then others that run or hold something."""
    wanted = {} if portfolio is None else portfolio.portfolio.strategies
    if live is not None:
        found = {status.name: _live_entry(status) for status in live.strategies}
    else:
        found = _stored_entries(holdings, set(wanted))
    # Those that belong to no strategy come last.
    others = sorted((name for name in found if name not in wanted), key=lambda name: name == ORPHAN_STRATEGY_NAME)
    names = [*wanted, *others]
    entries = []
    for name in names:
        entry = found.get(name)
        if entry is None:
            entry = Entry(name, "not_started")
            if live is not None:
                entry.notes.append("It was added after Atlas started, so it starts with the next start.")
        if name in wanted:
            entry.in_portfolio, entry.weight = True, formatting.percent(wanted[name].weight)
            entry.drift_rule, entry.half_size = _drift_words(wanted[name]), name in halved
        if not entry.orphan:
            entry.release, entry.release_problem = release_of(store, name)
            if entry.release is not None:
                entry.symbols = entry.symbols or entry.release.symbols
            elif name not in wanted:
                entry.release_problem = None  # an old strategy that only holds something needs no release
        entries.append(entry)
    return entries


def _live_entry(status: StrategyStatus) -> Entry:
    entry = Entry(
        status.name,
        status.state,
        reason=status.reason,
        since=status.since,
        symbols=tuple(status.symbols),
        holdings=[_held(p.symbol, p.quantity, p.avg_entry_price, p.currency) for p in status.positions],
        entry_orders=status.working_orders,
        no_entries=status.no_entries,
        times_stopped=status.times_stopped,
    )
    entry.can_pause = status.state == "active"
    entry.can_resume = status.state in ("paused", *_STOPPED_AFTER_ERRORS) and status.release_id is not None
    # ``live.py`` reduces only for a strategy that is active or paused, and for positions without one.
    entry.can_reduce = status.state in ("active", "paused", "no_strategy")
    if not status.running and status.state in ("active", "paused"):
        entry.notes.append("It does not run now, so its closing rule does not run either.")
    if status.state in _STOPPED_AFTER_ERRORS:
        note = "Its closing rule does not run, because its code failed."
        if entry.holdings:
            note += " Stop-loss and target stay at IBKR. Check them, or close the position."
        entry.notes.append(note)
    return entry


def _stored_entries(holdings: Holdings, wanted: set[str]) -> dict[str, Entry]:
    """As the databases have them, for the time in which Atlas does not answer."""
    positions: dict[str, list[Holding]] = {}
    for position in holdings.positions:
        positions.setdefault(position.strategy_name, []).append(
            _held(position.symbol, position.quantity, position.avg_entry_price, position.currency)
        )
    orders: dict[str, int] = {}
    for order in holdings.orders:
        if not order.protects:
            orders[order.strategy_name] = orders.get(order.strategy_name, 0) + 1
    names = dict.fromkeys([*sorted(wanted), *sorted(positions), *sorted(orders)])
    entries = {}
    for name in names:
        entry = _from_record(name, holdings.strategies.get(name))
        entry.holdings = positions.get(name, [])
        entry.entry_orders = orders.get(name, 0)
        entries[name] = entry
    return entries


def stored_entry(holdings: Holdings, name: str) -> Entry:
    """A strategy that only the databases know, as it was last recorded."""
    return _from_record(name, holdings.strategies.get(name))


def _from_record(name: str, record: StoredStrategy | None) -> Entry:
    if name == ORPHAN_STRATEGY_NAME:
        return Entry(name, "no_strategy", reason="IBKR holds this, but no strategy of Atlas bought it")
    if record is None:
        return Entry(name, "not_started")
    state, reason = record.state, record.reason
    entry = Entry(name, state, reason=reason, since=record.since, times_stopped=record.times_stopped)
    if state == "paused" and reason == _SHUTDOWN_PAUSE:
        entry.state, entry.reason = "active", None
        entry.notes.append("It goes on at the next start of Atlas.")
    return entry


def _offers(account: Account, portfolio: PortfolioView | None, store: ReleaseStore) -> tuple[list[Offer], str | None]:
    """Releases that could be added, and why not if they cannot."""
    if portfolio is None:
        return [], None
    try:
        names = store.names()
    except (ReleaseError, OSError) as exc:
        logger.warning("The releases cannot be read: %s", exc, extra=_DOMAIN)
        return [], f"The releases cannot be read. {exc}."
    if account.mode == "live" and not names:
        return [], (
            "No release is promoted to live trading yet. A release is promoted to live on its page under Strategies."
        )
    offers = []
    for name in names:
        if name in portfolio.portfolio.strategies:
            continue
        release, problem = release_of(store, name)
        if release is None or release.level == store.level:
            offers.append(Offer(name, release, problem))
    return offers, None


# ── The kill switch page ─────────────────────────────────────────────────


@dataclass(frozen=True)
class KillPage:
    """What the kill switch page of an account shows."""

    account: Account
    view: ProcessView
    on: bool
    since: datetime | None
    positions: list[tuple[str, Holding]]
    orders: list[tuple[str, str, str, str, str, str]]
    """Strategy, symbol, side of the order, type, shares left, status."""
    written_at: datetime | None
    stuck: bool
    """Positions are open and the process has given no sign for over a minute."""
    problems: tuple[str, ...]


def kill_page(dashboard: Dashboard, mode: str) -> KillPage:
    """The kill switch page of the account of *mode*."""
    process = dashboard.trading[mode]
    account = process.account
    view = process.look()
    holdings = read_holdings(account)
    since = _file_time(account)
    moments = [moment for moment in (holdings.heartbeat, holdings.newest_order) if moment is not None]
    written_at = max(moments, default=None)

    positions = [
        (p.strategy_name, _held(p.symbol, p.quantity, p.avg_entry_price, p.currency)) for p in holdings.positions
    ]
    stuck = False
    if since is not None and positions and view.running:
        log = file_facts(account.log_file).modified
        signs = [*moments, since, *([] if log is None else [datetime.fromtimestamp(log, UTC)])]
        stuck = view.state is ProcessState.SILENT or datetime.now(UTC) - max(signs) > _NO_SIGN

    return KillPage(
        account=account,
        view=view,
        on=_exists(account),
        since=since,
        positions=positions,
        orders=[
            (o.strategy_name, o.symbol, o.action, o.order_type, number(o.remaining), o.status) for o in holdings.orders
        ],
        written_at=written_at,
        stuck=stuck,
        problems=holdings.problems,
    )


def _file_time(account: Account) -> datetime | None:
    """When the kill switch file was last written, or ``None`` if it is not there."""
    try:
        return datetime.fromtimestamp(account.kill_switch_file.stat().st_mtime, UTC)
    except OSError:
        return None

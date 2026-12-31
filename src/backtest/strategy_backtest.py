"""Runs strategies over history the way they trade live, one session after the other.

Every morning each strategy that is due decides on the last close, as
``daily_runner.py`` does, and its orders pass the limits of the risk gate. The
rules come from ``src/core/order_rules.py``, which live trading uses too. The
order of the steps, and what fills on a daily bar, are defined here and in
``daily_fills.py``. ``docs/specs/strategy-backtest/spec.md`` has the requirements.
"""

from __future__ import annotations

import copy
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pandas as pd
from pydantic import ValidationError

from src.backtest.daily_fills import CommissionRule, DayBar, FillRule
from src.backtest.sessions import all_days
from src.backtest.simulated_account import Bracket, SimulatedAccount
from src.core.bar_checks import BarChecker, describe, usable_bars
from src.core.config import TransactionCostConfig
from src.core.const import EXTRA_BARS, NAME_MAX_LENGTH, NAME_PATTERN
from src.core.errors import StrategyBacktestError
from src.core.markets import MARKETS, first_to_open
from src.core.order_rules import (
    affordable_shares,
    brackets_fit,
    brackets_fit_entry,
    concentration_problem,
    currency_exposure_problem,
    derived_entry_price,
    exit_goal,
    extends_position,
    is_due,
    largest_size,
    last_weekly_run,
    new_sessions,
    new_sessions_of_other,
    price_is_acceptable,
    sessions_held,
    shares_for_capital,
    to_tick,
    used_up_by,
    whole_shares,
)
from src.core.position_sizes import PositionSizes
from src.core.precision import to_execution_decimal
from src.core.rebalance import RebalanceOrders
from src.strategy.base import BaseStrategy
from src.strategy.base_universe import BaseUniverseStrategy
from src.strategy.decision import LESS_THAN_ONE_SHARE, CloseRequest, ask_strategy
from src.strategy.models import PortfolioTarget, PositionView, SignalOutput
from src.strategy.universe_rules import atr_bracket_of, atr_bracket_prices, within_universe


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from datetime import date
    from typing import Literal

    from src.backtest.simulated_account import ClosedTrade, Position, StrategyDay
    from src.core.bar_checks import AcceptedJumps, BarFinding
    from src.core.config import ExecutionConfig, SystemConfig
    from src.core.currency import ExchangeRates
    from src.core.entry_fills import EntryMoment
    from src.core.markets import Market
    from src.core.rebalance import DeltaOrder
    from src.core.traded_past import DayTerms, TradedPast


__all__: list[str] = [
    "PortfolioDay",
    "SignalRecord",
    "SimulatedOrder",
    "StrategyBacktestResult",
    "StrategyBacktester",
    "TradedStrategy",
    "market_of_strategy",
]

_USD = "USD"
_PRICES = ("open", "high", "low", "close")
_RECENT_SESSIONS = 31
_ZERO = Decimal(0)
_ONE = Decimal(1)


@dataclass(frozen=True)
class TradedStrategy:
    """A strategy as it takes part in a run. A universe strategy has its symbols and schedule itself."""

    strategy: BaseStrategy | BaseUniverseStrategy
    weight: float
    symbol: str = ""
    schedule: Literal["daily", "weekly"] = "daily"
    release: str = ""
    """Name under which a release of it trades, if it is one."""

    @property
    def name(self) -> str:
        """Name of the strategy in the results."""
        return self.release or self.strategy.name

    @property
    def symbols(self) -> list[str]:
        """What it trades."""
        return self.strategy.universe_symbols if isinstance(self.strategy, BaseUniverseStrategy) else [self.symbol]

    @property
    def extra_symbols(self) -> list[str]:
        """What it reads the bars of without trading it."""
        return [] if isinstance(self.strategy, BaseUniverseStrategy) else self.strategy.extra_symbols

    @property
    def frequency(self) -> str:
        """How often it runs."""
        return self.strategy.rebalance_frequency if isinstance(self.strategy, BaseUniverseStrategy) else self.schedule


@dataclass
class SimulatedOrder:
    """One order and what became of it."""

    action: str
    order_type: Literal["MKT", "LMT", "STP LMT", "STP"]
    good_for: Literal["OPG", "DAY"]
    """The opening auction only, or the whole day."""
    quantity: Decimal
    limit_price: Decimal | None = None
    entry_stop: Decimal | None = None
    """The level that the price has to reach first."""
    brackets: tuple[Decimal, Decimal] | None = None
    """Stop-loss and target."""
    exit_reason: str | None = None
    """Why the position gets smaller, for an order that does that."""
    refused: str | None = None
    """Why it was not sent."""
    filled_quantity: Decimal = _ZERO
    fill_price: Decimal | None = None


@dataclass
class SignalRecord:
    """What a strategy wanted on one morning, and what came of it, in the words of live trading."""

    day: date
    strategy: str
    symbol: str | None
    """``None`` if it is about the whole portfolio of a universe strategy."""
    outcome: str
    reason: str | None = None
    signal: int | None = None
    wanted: Decimal | None = None
    """Signed position."""
    last_close: Decimal | None = None
    orders: list[SimulatedOrder] = field(default_factory=list)
    """More than one only for a reversal: the exit, then the entry on the other side."""


@dataclass(frozen=True)
class PortfolioDay:
    """The whole account at the close of a day, in one view currency."""

    day: date
    currency: str
    equity: Decimal
    exposure: Decimal
    cost: Decimal


@dataclass
class StrategyBacktestResult:
    """Everything that a run found out."""

    currencies: tuple[str, ...]
    """The view currencies, the base currency of the account first."""
    portfolio: list[PortfolioDay] = field(default_factory=list)
    strategies: list[StrategyDay] = field(default_factory=list)
    trades: list[ClosedTrade] = field(default_factory=list)
    signals: list[SignalRecord] = field(default_factory=list)
    open_positions: list[Position] = field(default_factory=list)
    findings: list[BarFinding] = field(default_factory=list)
    """What is wrong or unusual in the bars, also before the first day. Strategies skipped the day after."""
    loss_limit_day: date | None = None
    """First day on which live would have reached the daily loss limit, judged on closes."""
    kill_switch_day: date | None = None
    """First day on which live would have reached the largest allowed drawdown, judged on closes."""
    entries: Counter[str] = field(default_factory=Counter)
    """Entry orders that were not refused, by strategy."""
    shortened: Counter[str] = field(default_factory=Counter)
    """Those that gate 5 made smaller than the strategy asked for."""
    stopped: bool = False


class StrategyBacktester:
    """Runs strategies together on one simulated account.

    *currencies* are the ones to report in, the base currency of the account
    first. *initial_equity* is in the base currency.
    """

    def __init__(
        self,
        config: SystemConfig,
        rates: ExchangeRates,
        *,
        initial_equity: Decimal,
        currencies: Sequence[str] = ("GBP", "USD"),
    ) -> None:
        self._config = config
        self._rates = rates
        self._initial_equity = initial_equity
        self._currencies = tuple(currencies)

    def run(
        self,
        strategies: Sequence[TradedStrategy],
        bars: Mapping[str, pd.DataFrame],
        sessions: Mapping[str, Sequence[date]],
        start: date,
        on_progress: Callable[[date], bool] | None = None,
        price_currencies: Mapping[str, str] | None = None,
        accepted_jumps: AcceptedJumps = (),
        past: TradedPast | None = None,
    ) -> StrategyBacktestResult:
        """Trade from *start* to the last of *sessions*.

        On each day the markets that are open take their turn, in the order in
        which they open. In a turn the single-symbol strategies of that market
        come first, then its universe strategies, both in the order of
        *strategies*. *bars* holds the daily bars of each symbol with a UTC
        index, *sessions* for each market of these symbols, by name, all days on which
        it was open, also before *start*. *on_progress* is called after each
        day and stops the run by returning ``False``.
        *price_currencies* names the symbols whose prices are not in USD,
        *accepted_jumps* the price jumps that are real.

        With *past*, the only strategy is a release and *start* the first day
        that it traded. It begins with the position it had, has the capital
        of each day, and sends nothing on a day on which live did not run it.
        What live would have done with the whole account is not judged.

        Raises ``StrategyBacktestError`` if a strategy fails, and
        ``MissingRateError`` if there is no exchange rate for a day.
        """
        price_currencies = price_currencies or {}
        _check_strategies(strategies)
        if past is not None and len(strategies) != 1:
            msg = "only one release at a time can be compared with what it traded"
            raise StrategyBacktestError(msg)
        checker = BarChecker(self._config.data, lambda: accepted_jumps)
        run = _Run(
            self._config,
            self._rates,
            self._initial_equity,
            self._currencies,
            strategies,
            bars,
            price_currencies,
            sessions,
        )
        run.past = past
        run.check_bars(
            {
                symbol: checker.findings(symbol, bars[symbol], sessions[self._config.execution.market_of(symbol).name])
                for symbol in run.symbols
            }
        )
        days = all_days(run.sessions)
        for day in days[bisect_left(days, start) :]:
            run.trade_day(day)
            if on_progress is not None and not on_progress(day):
                run.result.stopped = True
                break
        run.finish()
        return run.result


def _costs_of(config: SystemConfig, symbol: str) -> TransactionCostConfig:
    """The cost settings of *symbol*'s market. A symbol without a listing is a US stock."""
    listing = config.execution.listing(symbol)
    if listing.market == "LONDON":
        return config.backtest.london_costs[listing.currency]
    return config.backtest.transaction_costs.get("equities", TransactionCostConfig())


def market_of_strategy(item: TradedStrategy, execution: ExecutionConfig) -> Market:
    """The market whose days the strategy goes by. It may read symbols of others, but trades in one, as in live."""
    names = {execution.market_of(symbol).name for symbol in item.symbols}
    if len(names) > 1:
        cities = " and ".join(sorted(MARKETS[name].city for name in names))
        msg = f"{item.name} trades symbols from {cities}, which open at different times"
        raise StrategyBacktestError(msg)
    return first_to_open(names)


def _check_strategies(strategies: Sequence[TradedStrategy]) -> None:
    names = [item.name for item in strategies]
    problems = [f"{name!r} is not a valid name" for name in names if not _is_name(name)]
    problems += [f"{name} is listed twice" for name in sorted({name for name in names if names.count(name) > 1})]
    problems += [
        f"{item.name} works on {item.strategy.timeframe} bars, only '1 day' is possible"
        for item in strategies
        if isinstance(item.strategy, BaseStrategy) and item.strategy.timeframe != "1 day"
    ]
    problems += [
        f"{item.name} names {symbol} as a symbol that it does not trade, but it trades it"
        for item in strategies
        for symbol in item.extra_symbols
        if symbol in item.symbols
    ]
    problems += [f"the weight of {item.name} is not above 0" for item in strategies if not item.weight > 0]
    if sum(to_execution_decimal(item.weight) for item in strategies) > 1:
        problems.append("the weights add up to more than 1")
    if not strategies or problems:
        raise StrategyBacktestError("; ".join(problems) or "no strategy to run")


def _is_name(name: str) -> bool:
    return len(name) <= NAME_MAX_LENGTH and NAME_PATTERN.match(name) is not None


class _Bars:
    """The usable daily bars of one symbol."""

    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = usable_bars(frame)
        self._frame.index = pd.DatetimeIndex(self._frame.index).as_unit("ns").rename("timestamp")
        self.days = [stamp.date() for stamp in self._frame.index]
        self._row = {day: row for row, day in enumerate(self.days)}
        self._by_day = {
            day: DayBar(day, *(to_execution_decimal(value) for value in values))
            for day, values in zip(self.days, self._frame[list(_PRICES)].itertuples(index=False), strict=True)
        }

    def on(self, day: date) -> DayBar | None:
        return self._by_day.get(day)

    def last_close(self, day: date) -> Decimal | None:
        """The newest close up to *day*."""
        row = bisect_right(self.days, day)
        return self._by_day[self.days[row - 1]].close if row else None

    def up_to(self, day: date, count: int) -> pd.DataFrame | None:
        """The last *count* bars, the newest of *day*. ``None`` if that day has none."""
        row = self._row.get(day)
        return None if row is None else self._frame.iloc[max(row + 1 - count, 0) : row + 1].copy()


@dataclass
class _Change:
    """A position change that is under way on the current day."""

    position: Position
    record: SignalRecord
    target: Decimal
    last_close: Decimal
    own_limit: Decimal | None
    entry_stop: Decimal | None
    """The level that the entry waits for."""
    brackets: tuple[Decimal, Decimal] | None
    """Stop-loss and target of the entry, or ``None`` for a universe strategy without them."""
    exit_reason: str = "signal"
    """Why the position gets smaller, if it does."""
    order: SimulatedOrder | None = None
    """The order that works now."""


@dataclass(frozen=True)
class _KnownPosition:
    """A position in the size that its strategy knows."""

    quantity: Decimal
    """Signed."""
    avg_entry_price: Decimal


@dataclass
class _WaitingBuys:
    """Buys of a rebalance that need the money of its sells."""

    item: TradedStrategy
    orders: list[DeltaOrder]
    target: PortfolioTarget
    frames: dict[str, pd.DataFrame]


class _Run:
    """The state of one run."""

    def __init__(
        self,
        config: SystemConfig,
        rates: ExchangeRates,
        initial_equity: Decimal,
        currencies: tuple[str, ...],
        strategies: Sequence[TradedStrategy],
        bars: Mapping[str, pd.DataFrame],
        price_currencies: Mapping[str, str],
        sessions: Mapping[str, Sequence[date]],
    ) -> None:
        self._rates = rates
        self.past: TradedPast | None = None
        self._terms: DayTerms | None = None
        """What live trading could work with today, if there is a *past*."""
        self._sizes = PositionSizes()
        """Smaller only on days on which live trading had made new positions smaller."""
        self._capital = _ZERO
        """The strategy's share of the account now, from the terms."""
        self._strategies = strategies
        self._market_of_strategy = {item.name: market_of_strategy(item, config.execution).name for item in strategies}
        self.sessions: dict[str, Sequence[date]] = {name: sessions[name] for name in self._market_of_strategy.values()}
        """Of the markets in which the strategies trade."""
        self._every_session = sessions
        """Also of the markets of which they only read symbols."""
        self._weights = {item.name: to_execution_decimal(item.weight) for item in strategies}
        self._bars = {
            symbol: _Bars(bars[symbol]) for item in strategies for symbol in [*item.symbols, *item.extra_symbols]
        }
        self._price_currency = {symbol: price_currencies.get(symbol, _USD) for symbol in self._bars}
        self._market_of_symbol = {symbol: config.execution.market_of(symbol).name for symbol in self._bars}
        self._currencies = currencies
        self._base = currencies[0]
        self._initial_equity = initial_equity
        self._initial: dict[str, Decimal] = {}
        self._account = SimulatedAccount([item.name for item in strategies], currencies, rates)
        self._fills = FillRule(config.backtest.default_slippage_bps)
        self._commissions = {symbol: CommissionRule(_costs_of(config, symbol)) for symbol in self._bars}
        self._weekly_day = config.execution.weekly_rebalance_day
        self._needed_pct = config.execution.min_fresh_data_pct
        self._bracket_overrides = config.execution.universe_bracket_overrides
        risk = config.risk
        self._max_shares = Decimal(risk.per_strategy_max_contracts)
        self._max_amounts = [
            to_execution_decimal(risk.per_strategy_max_notional),
            to_execution_decimal(risk.max_position_size),
        ]
        self._concentration_pct = to_execution_decimal(risk.concentration_limit_pct)
        max_currency = risk.max_currency_exposure_pct
        self._max_currency_pct = to_execution_decimal(max_currency) if max_currency is not None else None
        self._exposure_of = {s: config.execution.listing(s).exposure_currency for s in self._bars}
        self._collar_pct = to_execution_decimal(risk.entry_collar_pct)
        self._stop_rule = risk.stop_entries
        self._stop_entries: dict[str, dict[date, bool]] = {item.name: {} for item in strategies}
        """Days on which each strategy sent an entry that waits for a level, and whether it filled."""
        self._daily_loss_limit = to_execution_decimal(risk.daily_loss_limit)
        self._max_drawdown_pct = to_execution_decimal(risk.kill_switch_max_drawdown_pct)
        self._marks: dict[str, Decimal] = {}
        """The prices that Atlas would know now."""
        self._equity = initial_equity
        """What Atlas would take for its equity now, in the base currency."""
        self._last_equity = initial_equity
        """At the last close."""
        self._highest_equity = initial_equity
        self.result = StrategyBacktestResult(currencies)
        self._findings: dict[str, dict[date, BarFinding]] = {}

    @property
    def symbols(self) -> list[str]:
        """Everything that the strategies trade or read."""
        return list(self._bars)

    def check_bars(self, findings: Mapping[str, Sequence[BarFinding]]) -> None:
        """Let strategies skip the day after each of these *findings* by symbol."""
        self._findings = {symbol: {finding.day: finding for finding in found} for symbol, found in findings.items()}
        every_one = [finding for found in findings.values() for finding in found]
        self.result.findings = sorted(every_one, key=lambda finding: (finding.day, finding.symbol))

    # ── One day ──────────────────────────────────────────────────────────

    def trade_day(self, day: date) -> None:
        """Give each market that is open its turn, the first to open first, and value everything at the close."""
        if not self._initial:
            before = [session for own in self.sessions.values() for session in own[: bisect_left(own, day)][-1:]]
            rates_of = max(before, default=day - timedelta(days=1))
            self._initial = {
                view: self._rates.convert(self._initial_equity, self._base, view, rates_of) for view in self._currencies
            }
            if self.past is not None:
                self._take_over(self.past, rates_of)
        if self.past is not None:
            self._terms = self.past.terms_on(day)
            self._capital = self._terms.capital
            self._equity = self._terms.account_equity
            self._use_size(self._terms.size_factor)
        markets = [MARKETS[name] for name, own in self.sessions.items() if day in own]
        for market in sorted(markets, key=lambda market: market.at(day, market.opens)):
            self._turn(market.name, day)
        self._close_from_outside(day)
        self._value(day)
        if self.past is not None:
            name = self._strategies[0].name
            self._sizes.forget_closed(name, {position.symbol for position in self._account.positions})

    def _turn(self, market: str, day: date) -> None:
        """Decide on the last close of *market*, and fill what fills of its orders, stops and targets."""
        past_sessions = self._sessions_before(market, day)
        rates_of = past_sessions[-1] if past_sessions else day - timedelta(days=1)
        bars = {symbol: self._bars[symbol].on(day) for symbol, own in self._market_of_symbol.items() if own == market}
        due = [
            item
            for item in self._strategies
            if self._market_of_strategy[item.name] == market
            and is_due(item.frequency, day, weekly_day=self._weekly_day, past_sessions=past_sessions)
        ]
        changes: list[_Change] = []
        waiting: list[_WaitingBuys] = []
        weekly_run = None  # those that are due then ask anew, and send no entry again
        if not is_due("weekly", day, weekly_day=self._weekly_day, past_sessions=past_sessions):
            weekly_run = last_weekly_run(day, weekly_day=self._weekly_day, past_sessions=past_sessions)
        for item in self._strategies:  # their order decides who gets what is left of a shared limit
            if self._market_of_strategy[item.name] != market:
                continue
            if all(item is not other for other in due):
                if isinstance(item.strategy, BaseStrategy) and self._entry_still_waits(item, weekly_run):
                    self._decide(item, item.strategy, day, past_sessions, changes, as_on=weekly_run)
            elif isinstance(item.strategy, BaseUniverseStrategy):
                self._rebalance(item, item.strategy, day, past_sessions, changes, waiting)
            else:
                self._decide(item, item.strategy, day, past_sessions, changes)
        self._trade_at_open(day, rates_of, bars, changes, waiting)
        self._trade_after_open(day, bars, changes)

    def _entry_still_waits(self, item: TradedStrategy, weekly_run: date | None) -> bool:
        """Whether a weekly strategy sent an entry since its last run that waits for a level, and none has filled."""
        if item.frequency != "weekly" or weekly_run is None:
            return False
        sent = [filled for when, filled in self._stop_entries[item.name].items() if when >= weekly_run]
        held = self._account.position(item.name, item.symbol, self._price_currency[item.symbol]).quantity
        return bool(sent) and not any(sent) and not held

    def _take_over(self, past: TradedPast, before: date) -> None:
        """Begin with the positions of the *past*. What they had gained *before* is in the equity already."""
        name = self._strategies[0].name
        self._stop_entries[name] |= past.stop_entries
        for held in past.positions:
            if held.symbol not in self._bars:
                msg = f"{name} began with a position in {held.symbol}, which it does not trade"
                raise StrategyBacktestError(msg)
            position = self._account.position(name, held.symbol, self._price_currency[held.symbol])
            for lot in held.lots:
                self._account.open(position, held.sign * lot.quantity, lot.price, lot.day, lot.commission)
            position.opened = held.opened
            left = abs(position.quantity)
            for quantity, stop, target in held.brackets:
                if covered := min(quantity, left):
                    position.brackets.append(Bracket(covered, stop, target))
                    left -= covered
            if held.smaller is not None:
                self._sizes.remember(name, held.symbol, held.smaller)
            close = self._bars[held.symbol].last_close(before)
            self._marks[held.symbol] = held.lots[-1].price if close is None else close
        for result in self._account.results(name, before, self._marks):
            self._initial[result.currency] -= result.profit

    def _use_size(self, factor: Decimal) -> None:
        """Give new positions the share of the full size that live trading gave them, see ``DriftCheck``."""
        item = self._strategies[0]
        if factor == self._sizes.factor(item.name):
            return
        self._sizes.set_factor(item.name, factor)
        if factor == 1 and isinstance(item.strategy, BaseUniverseStrategy):
            self._sizes.fill_up(item.name)

    def _held_as_wanted(self, position: Position) -> Decimal:
        """The position in the size that its strategy knows."""
        return self._sizes.as_wanted(position.strategy, position.symbol, position.quantity)

    def _close_from_outside(self, day: date) -> None:
        """Book what was closed, but not by the strategy, as far as the simulation holds it too."""
        if self.past is None:
            return
        for done in self.past.outside_closes.get(day, ()):
            name = self._strategies[0].name
            position = self._account.position(name, done.symbol, self._price_currency.get(done.symbol, _USD))
            if not position.lots or done.side == _action(position.quantity):
                continue
            old = position.brackets[-1:]
            self._close(position, min(done.quantity, abs(position.quantity)), done.price, day, done.reason)
            if position.lots and old:
                position.brackets = [Bracket(abs(position.quantity), old[0].stop, old[0].target)]

    def finish(self) -> None:
        """Hand over what the account holds."""
        self.result.trades = self._account.trades
        self.result.open_positions = self._account.positions

    # ── Before the open: single-symbol strategies ────────────────────────

    def _decide(
        self,
        item: TradedStrategy,
        strategy: BaseStrategy,
        day: date,
        past_sessions: Sequence[date],
        changes: list[_Change],
        *,
        as_on: date | None = None,
    ) -> None:
        """Call the strategy and make its first order, if it wants a change.

        With *as_on* it decides on the bars that it had on that day, to send
        an entry again that still waits for its level.
        """
        symbol = item.symbol
        record = self._record(day, item.name, symbol, "missed")
        inputs = self._inputs(item, strategy, day, past_sessions, as_on)
        if isinstance(inputs, str):
            record.reason = inputs
            return
        newest, frame, other_bars = past_sessions[-1], *inputs
        last_close = to_execution_decimal(float(frame["close"].iloc[-1]))
        record.last_close = last_close
        self._marks[symbol] = self._bars[symbol].last_close(newest) or last_close
        position = self._account.position(item.name, symbol, self._price_currency[symbol])
        held = self._view(position, day)
        answer = _ask(item.name, day, lambda: _validated(ask_strategy(strategy, frame, held, other_bars)))
        if isinstance(answer, CloseRequest):
            record.wanted = _ZERO
            change = _Change(position, record, _ZERO, last_close, None, None, None, exit_reason=answer.reason)
            self._send(change, newest, changes)
            if record.orders:
                record.reason = answer.reason
            return
        record.signal = answer.signal
        if answer.signal == 0:
            record.outcome = "no_signal"
            return

        record.wanted = self._wanted(answer, position, last_close, newest)
        if not record.wanted and not position.quantity and answer.target_position_size and answer.capital_share:
            record.outcome, record.reason = "skipped", LESS_THAN_ONE_SHARE
            return
        if record.wanted == self._held_as_wanted(position):
            record.outcome = "no_delta"
            return
        prices = answer.metadata
        change = _Change(
            position=position,
            record=record,
            target=record.wanted,
            last_close=last_close,
            own_limit=_decimal(prices.limit_price),
            entry_stop=_level(prices.entry_stop_price),
            brackets=(
                to_tick(to_execution_decimal(prices.stop_loss_price)),
                to_tick(to_execution_decimal(prices.take_profit_price)),
            ),
        )
        self._send(change, newest, changes)

    def _inputs(
        self,
        item: TradedStrategy,
        strategy: BaseStrategy,
        day: date,
        past_sessions: Sequence[date],
        as_on: date | None,
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]] | str:
        """The bars of the strategy and of its extra symbols, or why it cannot run on *day*."""
        if not past_sessions:
            return "no session before this day"
        newest = _last_before(past_sessions, as_on)
        if newest is None:
            return "no session before this day"
        count = strategy.min_warmup_bars + EXTRA_BARS
        frame = self._bars[item.symbol].up_to(newest, count)
        if frame is None or self._bars[item.symbol].on(past_sessions[-1]) is None:
            return f"no daily bar for {newest if frame is None else past_sessions[-1]}"
        if len(frame) < strategy.min_warmup_bars:
            return f"it needs {strategy.min_warmup_bars} daily bars and there are {len(frame)}"
        findings = self._new_findings(item, [item.symbol], day, past_sessions, as_on)
        others: dict[str, pd.DataFrame] = {}
        for symbol in item.extra_symbols:
            theirs = self._sessions_before(self._market_of_symbol[symbol], day)
            last = _last_before(theirs, as_on)
            bars = self._bars[symbol].up_to(last, count) if last is not None else None
            if bars is None or self._bars[symbol].on(theirs[-1]) is None:
                return f"no daily bar of {symbol} for {(last if bars is None else theirs[-1]) or 'any day before'}"
            others[symbol] = bars
            new: Iterable[date] = [session for session in theirs if as_on is not None and session >= as_on]
            if as_on is None:
                new = new_sessions_of_other(
                    item.frequency, day, weekly_day=self._weekly_day, own_sessions=past_sessions, their_sessions=theirs
                )
            findings += [self._findings[symbol][session] for session in new if session in self._findings[symbol]]
        return describe(findings) if findings else (frame, others)

    def _sessions_before(self, market: str, day: date) -> Sequence[date]:
        """The last sessions of *market* that had closed when a strategy decides before the open of *day*."""
        sessions = self._every_session[market]
        index = bisect_left(sessions, day)
        return sessions[max(index - _RECENT_SESSIONS, 0) : index]

    def _wanted(self, signal: SignalOutput, position: Position, last_close: Decimal, rates_of: date) -> Decimal:
        """The signed position that a signal asks for, in whole shares."""
        size = to_execution_decimal(signal.target_position_size)
        if signal.capital_share is None or not size:
            return whole_shares(signal.signal * size)
        price, level = last_close, _level(signal.metadata.entry_stop_price)
        if level is not None:
            price = self._entry_cost("BUY" if signal.signal > 0 else "SELL", level, signal.metadata.limit_price)
        return shares_for_capital(
            signal.signal,
            to_execution_decimal(signal.capital_share),
            self._allocated(position.strategy),
            price * self._into_base(position.symbol, rates_of),
            held=self._held_as_wanted(position),
        )

    def _entry_cost(self, action: str, level: Decimal, own_limit: float | None) -> Decimal:
        """The most that a share counts for if its entry waits for *level*."""
        return self._stop_rule.cost(action, level, self._stop_rule.limit(action, level, _decimal(own_limit)))

    def _view(self, position: Position, day: date) -> PositionView | None:
        """What the strategy is told about its position before the open of *day*."""
        if not position.lots or position.opened is None:
            return None
        sessions = self.sessions[self._market_of_symbol[position.symbol]]
        return PositionView(
            side="long" if position.sign > 0 else "short",
            quantity=float(abs(self._held_as_wanted(position))),
            avg_entry_price=float(position.avg_entry_price),
            sessions_held=sessions_held(position.opened, sessions[: bisect_left(sessions, day)]),
        )

    def _new_findings(
        self,
        item: TradedStrategy,
        symbols: Iterable[str],
        day: date,
        past_sessions: Sequence[date],
        as_on: date | None = None,
    ) -> list[BarFinding]:
        """What is wrong with the bars that are new to the strategy, or that came since *as_on*."""
        sessions = (
            new_sessions(item.frequency, day, weekly_day=self._weekly_day, past_sessions=past_sessions)
            if as_on is None
            else [session for session in past_sessions if session >= as_on]
        )
        return [
            self._findings[symbol][session]
            for symbol in symbols
            for session in sessions
            if session in self._findings[symbol]
        ]

    def _record(self, day: date, strategy: str, symbol: str | None, outcome: str) -> SignalRecord:
        record = SignalRecord(day, strategy, symbol, outcome)
        self.result.signals.append(record)
        return record

    # ── Before the open: universe strategies ─────────────────────────────

    def _rebalance(
        self,
        item: TradedStrategy,
        strategy: BaseUniverseStrategy,
        day: date,
        past_sessions: Sequence[date],
        changes: list[_Change],
        waiting: list[_WaitingBuys],
    ) -> None:
        """Get the target portfolio and send the sells, and the buys that the free capital covers."""
        newest = past_sessions[-1] if past_sessions else None
        frames: dict[str, pd.DataFrame] = {}
        for symbol in item.symbols:
            frame = self._bars[symbol].up_to(newest, strategy.min_warmup_bars + EXTRA_BARS) if newest else None
            if frame is not None and len(frame) >= strategy.min_warmup_bars:
                frames[symbol] = frame
        if newest is None or 100.0 * len(frames) / len(item.symbols) < self._needed_pct:
            self._record(day, item.name, None, "missed").reason = (
                f"only {len(frames)} of {len(item.symbols)} symbols have the close of {newest}, "
                f"and it needs {self._needed_pct:.0f}%"
            )
            return
        if findings := self._new_findings(item, frames, day, past_sessions):
            self._record(day, item.name, None, "missed").reason = describe(findings)
            return
        closes = {symbol: float(frame["close"].iloc[-1]) for symbol, frame in frames.items()}
        self._marks |= {symbol: to_execution_decimal(close) for symbol, close in closes.items()}
        target = _ask(
            item.name, day, lambda: PortfolioTarget.model_validate(strategy.generate_portfolio(copy.deepcopy(frames)))
        )
        target = within_universe(target, item.symbols, item.name)
        orders = RebalanceOrders.compute(
            portfolio_target=target,
            snapshot_prices=closes,
            portfolio_equity=self._allocated(item.name),
            current_positions={
                position.symbol: _KnownPosition(self._held_as_wanted(position), position.avg_entry_price)
                for position in self._account.positions
                if position.strategy == item.name and position.symbol in closes  # missing data is no reason to sell
            },
            rebalance_id="",
            rates={symbol: self._into_base(symbol, newest) for symbol in closes},
            entry_costs={
                symbol: self._entry_cost("BUY", to_tick(to_execution_decimal(level)), target.limit_prices.get(symbol))
                for symbol, level in target.entry_stop_prices.items()
            },
        )
        if not orders:
            self._record(day, item.name, None, "no_signal").reason = "the portfolio already matches the target"
            return
        buys = _WaitingBuys(item, [], target, frames)
        sells = any(order.action == "SELL" for order in orders)
        for order in orders:
            affordable = self._affordable(order, item.name, newest, changes)
            if order.action == "BUY" and sells and affordable < order.quantity:
                buys.orders.append(order)
                record = self._record(day, item.name, order.symbol, "waiting")
                record.reason, record.wanted = "needs the money from the sells", order.target
                record.last_close = order.limit_price
            else:
                self._send_delta(buys, order, affordable, day, newest, changes)
        if buys.orders:
            waiting.append(buys)

    def _into_base(self, symbol: str, rates_of: date) -> Decimal:
        """What one unit of the currency of *symbol*'s prices is worth in the base currency."""
        return self._rates.rate(self._price_currency[symbol], self._base, rates_of).value

    def _allocated(self, name: str) -> Decimal:
        """The strategy's share of the equity, in the base currency like all limits."""
        return self._capital if self.past is not None else self._equity * self._weights[name]

    def _affordable(self, order: DeltaOrder, name: str, rates_of: date, others: Sequence[_Change]) -> Decimal:
        """Whole shares that the free capital of the strategy covers."""
        used = sum(
            (
                abs(held.quantity) * self._marks[held.symbol] * self._into_base(held.symbol, rates_of)
                for held in self._account.positions
                if held.strategy == name
            ),
            _ZERO,
        )
        reserved = sum(
            (
                amount
                for (other, symbol), amount in self._pending(others, rates_of).items()
                if other == name and symbol != order.symbol
            ),
            _ZERO,
        )
        free = max(self._allocated(name) - used, _ZERO) - reserved
        return affordable_shares(free, order.cost * self._into_base(order.symbol, rates_of))

    def _send_delta(
        self,
        buys: _WaitingBuys,
        order: DeltaOrder,
        affordable: Decimal,
        day: date,
        rates_of: date,
        changes: list[_Change],
        *,
        before_open: bool = True,
    ) -> _Change | None:
        """Send one order of a rebalance, a buy only as far as the free capital goes."""
        name, symbol, buying = buys.item.name, order.symbol, order.action == "BUY"
        record = self._record(day, name, symbol, "skipped")
        record.last_close, record.wanted = order.limit_price, order.target
        if buying and affordable <= _ZERO:
            record.reason = "not enough free capital for one share"
            return None
        if buying:
            record.wanted = order.target - order.quantity + min(affordable, order.quantity)
        record.signal = 1
        change = _Change(
            position=self._account.position(name, symbol, self._price_currency[symbol]),
            record=record,
            target=record.wanted,
            last_close=order.limit_price,
            own_limit=_decimal(buys.target.limit_prices.get(symbol)) if buying else None,
            entry_stop=_level(buys.target.entry_stop_prices.get(symbol)) if buying else None,
            brackets=self._atr_brackets(buys, order),
            exit_reason="target_weight",
        )
        self._send(change, rates_of, changes, before_open=before_open)
        return change

    def _atr_brackets(self, buys: _WaitingBuys, order: DeltaOrder) -> tuple[Decimal, Decimal] | None:
        assert isinstance(buys.item.strategy, BaseUniverseStrategy)
        rule = atr_bracket_of(buys.item.strategy, buys.item.name, self._bracket_overrides)
        if rule is None:
            return None
        price = float(order.limit_price)
        if order.action == "BUY":
            price = buys.target.entry_stop_prices.get(order.symbol, price)
        stop, target = atr_bracket_prices(order.symbol, "BUY", price, buys.frames[order.symbol], rule)
        return to_tick(to_execution_decimal(stop)), to_tick(to_execution_decimal(target))

    # ── Orders and limits ────────────────────────────────────────────────

    def _send(self, change: _Change, rates_of: date, changes: list[_Change], *, before_open: bool = True) -> None:
        """Make the first order of a change and note its outcome."""
        if self._terms is not None and self._terms.not_run is not None:
            change.record.outcome, change.record.reason = "skipped", f"not run live: {self._terms.not_run}"
            return
        held = change.position.quantity
        if self.past is not None:
            wanted, key = change.target, (change.position.strategy, change.position.symbol)
            scaled = self._sizes.scaled(*key, held, wanted)
            self._sizes.remember(*key, scaled)
            change.target = scaled.target
            if held == change.target == _ZERO and wanted != _ZERO:
                change.record.outcome, change.record.reason = "rejected", "half_size_is_less_than_one_share"
                return
            if held == change.target:
                change.record.outcome = "no_delta"
                return
        if extends_position(held, change.target):
            self._order_entry(change, rates_of, changes, before_open=before_open)
        else:
            quantity = exit_goal(held, change.target) - held
            order = SimulatedOrder(_action(quantity), "MKT", "OPG", abs(quantity))
            order.exit_reason = "reversal" if held * change.target < _ZERO else change.exit_reason
            self._add_order(change, order)
        first = change.record.orders[0]
        change.record.outcome, change.record.reason = (
            ("rejected", first.refused) if first.refused else ("submitted", None)
        )
        if change.order is not None:
            changes.append(change)

    def _order_entry(self, change: _Change, rates_of: date, others: list[_Change], *, before_open: bool) -> None:
        """Make the order that opens a position or adds to it, unless a limit refuses it."""
        quantity = change.target - change.position.quantity
        action = _action(quantity)
        price, level = change.own_limit, change.entry_stop
        in_auction = price is None and level is None and before_open and self._has_opening_limits(change)
        limit: Decimal | None
        if level is not None:
            limit = self._stop_rule.limit(action, level, price)
        elif price is not None:
            limit = to_tick(price)
        else:
            limit = derived_entry_price(action, change.last_close, self._collar_pct)
        order = SimulatedOrder(
            action=action,
            order_type="LMT" if level is None else "STP" if limit is None else "STP LMT",
            good_for="OPG" if in_auction else "DAY",
            quantity=abs(quantity),
            limit_price=limit,
            entry_stop=level,
            brackets=change.brackets,
        )
        self._check(change, order, rates_of, others)
        self._add_order(change, order)
        if level is not None and not order.refused:
            self._stop_entries[change.position.strategy].setdefault(change.record.day, False)

    def _has_opening_limits(self, change: _Change) -> bool:
        return MARKETS[self._market_of_symbol[change.position.symbol]].has_opening_limits

    @staticmethod
    def _add_order(change: _Change, order: SimulatedOrder) -> None:
        change.record.orders.append(order)
        change.order = None if order.refused else order

    def _pending(self, changes: Sequence[_Change], rates_of: date) -> dict[tuple[str, str], Decimal]:
        """What entries that still work could add in the base currency, by strategy and symbol."""
        pending: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        for change in changes:
            order = change.order
            if order is not None and order.order_type != "MKT":
                name, symbol = change.position.strategy, change.position.symbol
                price = self._cost(order, self._marks[symbol])
                pending[name, symbol] += order.quantity * price * self._into_base(symbol, rates_of)
        return pending

    def _cost(self, order: SimulatedOrder, last_price: Decimal) -> Decimal:
        """What one share of an entry counts for: the most it can cost if it waits for a level, else the last price."""
        if order.entry_stop is None:
            return last_price
        return self._stop_rule.cost(order.action, order.entry_stop, order.limit_price)

    def _check(self, change: _Change, order: SimulatedOrder, rates_of: date, others: list[_Change]) -> None:
        """Gates 5 to 9 of the risk gate. Shortens the order, or notes why it is refused."""
        name, symbol = change.position.strategy, change.position.symbol
        price = change.last_close * self._into_base(symbol, rates_of)
        cost = self._cost(order, change.last_close) * self._into_base(symbol, rates_of)
        size = min(order.quantity, largest_size(cost, max_shares=self._max_shares, max_amounts=self._max_amounts))
        value = size * cost
        pending = self._pending([other for other in others if other is not change], rates_of)
        of_strategy = value + sum((amount for (other, _), amount in pending.items() if other == name), _ZERO)
        for position in self._account.positions:
            if position.strategy == name:
                held = abs(position.quantity)
                of_strategy += held * self._marks[position.symbol] * self._into_base(position.symbol, rates_of)
        shared_limit = self._concentration_problem(change, value, price, pending) or self._currency_problem(
            change, value if order.action == "BUY" else -value, others, rates_of
        )

        if self._terms is not None and self._terms.entry_block is not None:
            order.refused = self._terms.entry_block
        elif size <= _ZERO:
            order.refused = "truncated_to_zero"
        elif shared_limit is not None:
            order.refused = shared_limit
        elif of_strategy > self._allocated(name):
            order.refused = "insufficient_capital"
        elif not self._price_is_allowed(order, change.last_close):
            order.refused = "price_cap_exceeded"
        elif whole_shares(size) <= _ZERO:
            order.refused = "less_than_one_share"
        elif change.brackets is not None and not brackets_fit_entry(
            order.action, order.limit_price, order.entry_stop, *change.brackets
        ):
            order.refused = "invalid_bracket_prices"
        else:
            self.result.entries[name] += 1
            if whole_shares(size) < order.quantity:
                self.result.shortened[name] += 1
            order.quantity = whole_shares(size)

    def _concentration_problem(
        self, change: _Change, order: Decimal, price: Decimal, pending: Mapping[tuple[str, str], Decimal]
    ) -> str | None:
        """Why the limit on one symbol refuses an entry of this value. All strategies count together."""
        symbol = change.position.symbol
        used = [
            (position.strategy, abs(position.quantity) * price)
            for position in self._account.positions
            if position.symbol == symbol
        ]
        used += [(user, amount) for (user, other), amount in pending.items() if other == symbol and amount]
        exposure = order + sum((amount for _, amount in used), _ZERO)
        problem = concentration_problem(exposure, self._equity, self._concentration_pct)
        return problem and used_up_by(problem, (user for user, _ in used), but=change.position.strategy)

    def _price_is_allowed(self, order: SimulatedOrder, last_close: Decimal) -> bool:
        """Gate 8. A level may be far from the last close, but the limit not far from the level."""
        if order.entry_stop is not None:
            return self._stop_rule.allows(order.action, order.entry_stop, order.limit_price)
        assert order.limit_price is not None
        ratio = self._collar_pct / 100
        return price_is_acceptable(order.action, order.limit_price, last_close, ratio, at_the_open=True)

    def _currency_problem(
        self, change: _Change, order: Decimal, others: Sequence[_Change], rates_of: date
    ) -> str | None:
        """Why the limit on foreign currencies refuses an entry of this signed value, if there is one."""
        currency = self._exposure_of[change.position.symbol]
        if self._max_currency_pct is None or currency == self._base:
            return None
        held = [
            (
                position.strategy,
                position.quantity * self._marks[position.symbol] * self._into_base(position.symbol, rates_of),
            )
            for position in self._account.positions
            if self._exposure_of[position.symbol] == currency
        ]
        waiting = [
            (name, amount if other.order is not None and other.order.action == "BUY" else -amount)
            for other in others
            if other is not change and self._exposure_of[other.position.symbol] == currency
            for (name, _), amount in self._pending([other], rates_of).items()
        ]
        problem = currency_exposure_problem(
            sum((value for _, value in held), _ZERO),
            order,
            [value for _, value in waiting],
            self._equity,
            self._max_currency_pct,
        )
        if problem is None:
            return None
        same_side = (name for name, value in (*held, *waiting) if value * order > _ZERO)
        return used_up_by(problem, same_side, but=change.position.strategy)

    # ── The session ──────────────────────────────────────────────────────

    def _trade_at_open(
        self,
        day: date,
        rates_of: date,
        bars: Mapping[str, DayBar | None],
        changes: list[_Change],
        waiting: list[_WaitingBuys],
    ) -> None:
        """*bars* are those of the market whose turn it is."""
        held = {position.symbol for position in self._account.positions}
        value_before = self._account.value(self._marks)

        closed_for_reversal: list[_Change] = []
        for change in sorted(changes, key=lambda change: change.order is None or change.order.order_type != "MKT"):
            bar, order = bars[change.position.symbol], change.order
            if order is None or bar is None:
                continue
            if order.order_type == "MKT":
                self._exit(change, order, self._fills.at_open(order.action, bar), day)
                if change.target != change.position.quantity:
                    closed_for_reversal.append(change)
            else:
                self._enter_at_open(change, bar)
        for position in self._account.positions:
            bar = bars.get(position.symbol)
            if bar is not None:  # stop-losses and targets that the open is beyond come before any later order
                self._run_brackets(position, DayBar(day, bar.open, bar.open, bar.open, bar.open))
        for change in closed_for_reversal:
            self._order_entry(change, rates_of, changes, before_open=False)
            self._enter_at_open(change, bars[change.position.symbol])
        if waiting:
            # Atlas now values its positions again. IBKR sends it the prices of what the account holds.
            held |= {position.symbol for position in self._account.positions}
            self._marks |= {symbol: bar.open for symbol, bar in bars.items() if symbol in held and bar is not None}
            if self._terms is not None:
                self._capital = self._terms.capital_after_sells
            for currency, value in self._account.value(self._marks).items():
                gain = value - value_before.get(currency, _ZERO)
                self._equity += self._rates.convert(gain, currency, self._base, rates_of)
        for buys in waiting:
            self._buy_after_sells(buys, day, rates_of, bars, changes)

    def _buy_after_sells(
        self,
        buys: _WaitingBuys,
        day: date,
        rates_of: date,
        bars: Mapping[str, DayBar | None],
        changes: list[_Change],
    ) -> None:
        for order in buys.orders:
            affordable = self._affordable(order, buys.item.name, rates_of, changes)
            sent = self._send_delta(buys, order, affordable, day, rates_of, changes, before_open=False)
            if sent is not None:
                self._enter_at_open(sent, bars[order.symbol])

    def _enter_at_open(self, change: _Change, bar: DayBar | None) -> None:
        """Fill an entry at the open if its limit allows it. An order for the auction is gone if not."""
        order = change.order
        if order is None or bar is None:
            return
        if order.entry_stop is not None:
            fill = self._fills.stop_entry(order.action, order.entry_stop, order.limit_price, bar)
            if fill is not None and fill.moment == "open":
                self._enter(change, order, fill.price, bar.day, fill.moment)
            return
        if order.limit_price is None:
            return
        price = self._fills.limit_at_open(order.action, order.limit_price, bar)
        if price is not None:
            self._enter(change, order, price, bar.day, "open")
        elif order.good_for == "OPG":
            change.order = None

    def _trade_after_open(self, day: date, bars: Mapping[str, DayBar | None], changes: list[_Change]) -> None:
        for change in changes:
            bar, order = bars[change.position.symbol], change.order
            if bar is None or order is None:
                continue
            if order.entry_stop is not None:
                fill = self._fills.stop_entry(order.action, order.entry_stop, order.limit_price, bar)
                if fill is not None:
                    self._enter(change, order, fill.price, day, fill.moment)
                continue
            if order.limit_price is None:
                continue
            price = self._fills.limit_after_open(order.action, order.limit_price, bar)
            if price is not None:
                self._enter(change, order, price, day, "return")
        for position in self._account.positions:
            bar = bars.get(position.symbol)
            if bar is not None:
                self._run_brackets(position, bar)

    def _run_brackets(self, position: Position, bar: DayBar) -> None:
        """Stop-losses first, the nearest one before the others, then targets."""
        action = "SELL" if position.sign > 0 else "BUY"
        for bracket in sorted(position.brackets, key=lambda bracket: -position.sign * bracket.stop):
            price = self._fills.stop(action, bracket.stop, bar, entered=bracket.entered)
            if price is not None:
                self._close(position, bracket.quantity, price, bar.day, "stop_loss")
                bracket.quantity = _ZERO
        for bracket in sorted(position.brackets, key=lambda bracket: position.sign * bracket.target):
            if bracket.quantity:
                price = self._fills.target(action, bracket.target, bar, entered=bracket.entered)
                if price is not None:
                    self._close(position, bracket.quantity, price, bar.day, "take_profit")
                    bracket.quantity = _ZERO
            bracket.entered = "open"
        position.brackets = [bracket for bracket in position.brackets if bracket.quantity]

    def _enter(self, change: _Change, order: SimulatedOrder, price: Decimal, day: date, moment: EntryMoment) -> None:
        signed = order.quantity if order.action == "BUY" else -order.quantity
        commission = self._commissions[change.position.symbol].commission(order.quantity, price)
        self._account.open(change.position, signed, price, day, commission)
        if change.brackets is not None:
            change.position.brackets.append(Bracket(order.quantity, *change.brackets, moment))
        order.filled_quantity, order.fill_price = order.quantity, price
        if order.entry_stop is not None:
            self._stop_entries[change.position.strategy][day] = True
        change.order = None

    def _exit(self, change: _Change, order: SimulatedOrder, price: Decimal, day: date) -> None:
        """Fill an exit, and let one stop-loss and target cover what is left."""
        position = change.position
        old = position.brackets[-1:]
        self._close(position, order.quantity, price, day, order.exit_reason or change.exit_reason)
        order.filled_quantity, order.fill_price = order.quantity, price
        change.order = None
        if position.lots and old:
            side = "BUY" if position.sign > 0 else "SELL"
            new = change.brackets
            keeps_old = new is None or not brackets_fit(side, change.last_close, *new)
            stop, target = (old[0].stop, old[0].target) if keeps_old or new is None else new
            position.brackets = [Bracket(abs(position.quantity), stop, target)]

    def _close(self, position: Position, quantity: Decimal, price: Decimal, day: date, reason: str) -> None:
        commission = self._commissions[position.symbol].commission(quantity, price)
        self._account.close(position, quantity, price, day, commission, reason)

    # ── The close ────────────────────────────────────────────────────────

    def _value(self, day: date) -> None:
        """Record the day at its close, and whether live would have stopped trading on it."""
        for symbol, bars in self._bars.items():
            bar = bars.on(day)
            if bar is not None:
                self._marks[symbol] = bar.close
        results = [result for item in self._strategies for result in self._account.results(item.name, day, self._marks)]
        self.result.strategies.extend(results)
        for view in self._currencies:
            of_view = [result for result in results if result.currency == view]
            self.result.portfolio.append(
                PortfolioDay(
                    day=day,
                    currency=view,
                    equity=self._initial[view] + sum((result.profit for result in of_view), _ZERO),
                    exposure=sum((result.exposure for result in of_view), _ZERO),
                    cost=sum((result.cost for result in of_view), _ZERO),
                )
            )
        equity = self.result.portfolio[-len(self._currencies)].equity
        if self.past is not None:
            return
        if self.result.loss_limit_day is None and self._last_equity - equity >= self._daily_loss_limit:
            self.result.loss_limit_day = day
        self._equity = self._last_equity = equity
        self._highest_equity = max(self._highest_equity, equity)
        drawdown_pct = (self._highest_equity - equity) / self._highest_equity * 100
        if self.result.kill_switch_day is None and drawdown_pct >= self._max_drawdown_pct:
            self.result.kill_switch_day = day


def _validated(answer: object) -> CloseRequest | SignalOutput:
    return answer if isinstance(answer, CloseRequest) else SignalOutput.model_validate(answer)


def _ask[Answer](name: str, day: date, question: Callable[[], Answer]) -> Answer:
    """The validated answer of a strategy. Live stops a strategy that fails, so a backtest of one is worth nothing."""
    try:
        return question()
    except ValidationError as exc:
        msg = f"{name} returned an invalid answer on {day}: {exc.errors()[0]['msg']}"
        raise StrategyBacktestError(msg) from exc
    except Exception as exc:
        msg = f"{name} failed on {day}: {type(exc).__name__}: {exc}"
        raise StrategyBacktestError(msg) from exc


def _decimal(price: float | None) -> Decimal | None:
    return to_execution_decimal(price) if price is not None else None


def _last_before(sessions: Sequence[date], day: date | None) -> date | None:
    """The newest of *sessions*, or the newest before *day*, if there is one."""
    return next((session for session in reversed(sessions) if day is None or session < day), None)


def _level(price: float | None) -> Decimal | None:
    """An entry stop price as it is sent."""
    return to_tick(to_execution_decimal(price)) if price is not None else None


def _action(quantity: Decimal) -> str:
    return "BUY" if quantity > _ZERO else "SELL"

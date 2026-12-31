"""Compares every strategy with its backtest after each close, asks the operator, and acts if it may (R73, R101, R103).

The arithmetic is in ``src/core/drift.py``. A fault in here never stops
trading: a strategy whose check failed runs as before, and an alert says so.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.const import STOP_ENTRY_TYPES
from src.core.drift import (
    DRIFT_PAUSE,
    HALF,
    TRADE_SESSIONS,
    Fall,
    Level,
    Limits,
    Step,
    advance,
    fall_now,
    limits_of,
    score_with,
    slippage_sign,
    trades_sign,
)
from src.core.errors import IBKRError
from src.core.waiting import sleep_or_stop, sleep_until
from src.execution.state.drift_records import DriftRecords, OrderCost, Session


if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.core.config import SystemConfig
    from src.core.types import NotifierProtocol
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orchestration.release_loader import LoadedReleases
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orders.execution import ExecutionManager
    from src.execution.orders.risk import DrawdownMonitor
    from src.execution.state.state import StatePersistence


__all__: list[str] = ["DriftCheck"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

AFTER_FINAL_BAR = timedelta(minutes=5)
RETRY_SECONDS: float = 300.0
_TRIES_BEFORE_ALERT = 12
"""About an hour."""
_CATCH_UP_SECONDS: float = 120.0
"""How long a morning run waits at most for a check that is missing."""
_SCORE_EVERY = timedelta(days=91)
_LEAST_SCORE = 0.80
_LONGEST_WINDOW = timedelta(days=100)
"""63 sessions with their weekends and holidays. A longer time has days on which Atlas did not run."""
_NOT_ITS_DECISION = frozenset({"operator", "kill_switch", "outside", "take_profit"})
_ONE = Decimal(1)
_NO_LIMITS = Limits(float("inf"), float("inf"))


class _MissingPriceError(Exception):
    """IBKR has no final daily bar yet."""


@dataclass(frozen=True)
class _Bar:
    open: float
    close: float


@dataclass(frozen=True)
class _Fill:
    """An order that filled, with its average price."""

    perm_id: int
    symbol: str
    side: int
    price: float
    stop: float | None


class DriftCheck:
    """Measures the strategies of all markets. Runs in the asyncio thread."""

    def __init__(  # noqa: PLR0913 - what it measures with, and what it acts on
        self,
        *,
        config: SystemConfig,
        releases: LoadedReleases,
        schedules: Mapping[str, MorningSchedule],
        state: StatePersistence,
        execution_manager: ExecutionManager,
        allocator: CapitalAllocator,
        equity_provider: DrawdownMonitor,
        requests: BrokerRequests,
        notifier: NotifierProtocol | None = None,
    ) -> None:
        self._config = config
        self._releases = releases
        self._schedules = schedules
        self._state = state
        self._records = DriftRecords(state.get_connection())
        self._execution = execution_manager
        self._sizes = execution_manager.sizes
        self._allocator = allocator
        self._equity = equity_provider
        self._requests = requests
        self._notifier = notifier
        self._limits: dict[str, Limits | None] = {}
        self._bars: dict[tuple[str, date], _Bar] = {}
        self._one_at_a_time = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()

    async def prepare(self) -> None:
        """Work out the limits, and end what belongs to an earlier release or setting. Call it before anything trades."""
        shares = self._config.drift.look_share, self._config.drift.act_share
        conn = self._state.get_connection()
        for name, item in self._releases.trading.items():
            expected = item.release.expected
            try:
                self._limits[name] = (
                    await asyncio.to_thread(limits_of, expected.returns, *shares) if expected is not None else None
                )
            except Exception:  # trading must start without it
                logger.critical("The limits of '%s' cannot be worked out", name, exc_info=True, extra=_DOMAIN)
                self._limits[name] = None
            if self._limits[name] is None:
                logger.warning(
                    "Falls of '%s' are not judged: its release has too few unseen days from research. "
                    "Test and promote it again to change that",
                    name,
                    extra=_DOMAIN,
                )
            with conn:
                self._records.replace_prompts(name, but_of=item.release.release_id)
            if self._config.drift.rule(name).drift_action == "alert" and self._sizes.factor(name) != _ONE:
                self._full_size_again(name, "drift_action was changed to alert")

    # ── When ─────────────────────────────────────────────────────────────

    async def run(self, *stop: asyncio.Event) -> None:
        """Check at once, and then after each close, until a *stop* event is set."""
        async with asyncio.TaskGroup() as markets:
            for schedule in self._schedules.values():
                markets.create_task(self._run_alone(schedule, *stop))

    async def _run_alone(self, schedule: MorningSchedule, *stop: asyncio.Event) -> None:
        """Check one market. A fault there must not reach the tasks that trade."""
        try:
            await self._run_market(schedule, *stop)
        except Exception as exc:
            logger.critical("The drift check in %s has ended", schedule.market.city, exc_info=True, extra=_DOMAIN)
            self._tell_failure(f"It ended in {schedule.market.city} until the next start: {type(exc).__name__}: {exc}")

    async def _run_market(self, schedule: MorningSchedule, *stop: asyncio.Event) -> None:
        names = [name for name in self._releases.trading if self._schedule_of(name) is schedule]
        failed = 0
        while names and not any(event.is_set() for event in stop):
            problems = [problem for name in names if (problem := await self._try(name)) is not None]
            failed = failed + 1 if problems else 0
            if failed == _TRIES_BEFORE_ALERT:
                self._tell_failure("; ".join(problems))
            if problems:
                going_on = await sleep_or_stop(RETRY_SECONDS, *stop)
            else:
                going_on = await sleep_until(self._next_check(schedule), *stop)
            if not going_on:
                return

    def _next_check(self, schedule: MorningSchedule) -> datetime:
        day = schedule.market.today()
        at = _final(schedule, day)
        return at if at > datetime.now(UTC) else _final(schedule, day + timedelta(days=1))

    async def catch_up(self, name: str) -> None:
        """Make sure that the last session is measured before the strategy runs. Never raises for a fault of its own."""
        if name not in self._releases.trading:
            return
        try:
            async with asyncio.timeout(_CATCH_UP_SECONDS):
                problem = await self._try(name)
        except TimeoutError:
            problem = f"'{name}': IBKR did not answer in time"
        if problem is not None:
            self._tell_failure(problem)

    async def _try(self, name: str) -> str | None:
        """Measure one strategy if a session is missing. Returns what went wrong."""
        try:
            async with self._one_at_a_time:
                await self._measure_if_due(name)
        except (IBKRError, _MissingPriceError) as exc:
            problem = f"'{name}': {exc}"
        except TimeoutError:
            problem = f"'{name}': IBKR did not answer"
        except Exception as exc:  # whatever it is, it must not reach the tasks that trade
            logger.warning("The drift check of '%s' failed", name, exc_info=True, extra=_DOMAIN)
            return f"'{name}': {type(exc).__name__}: {exc}"
        else:
            return None
        logger.warning("No drift check yet of %s", problem, extra=_DOMAIN)
        return problem

    def _tell_failure(self, problem: str) -> None:
        text = (
            f"The drift check could not be made. {problem}. The strategy trades as before, and the next check "
            "covers this day too"
        )
        logger.critical(text, extra=_DOMAIN)
        self._notify("HIGH", "limits_unchecked", text, None)

    # ── One check ────────────────────────────────────────────────────────

    async def _measure_if_due(self, name: str) -> None:
        release_id = self._releases.trading[name].release.release_id
        schedule = self._schedule_of(name)
        await schedule.refresh()
        today = schedule.market.today()
        closed = schedule.is_trading_day(today) and datetime.now(UTC) >= _final(schedule, today)
        day = today if closed else schedule.last_session

        begins = self._records.must_begin(name, release_id)
        before = self._records.sessions(name, release_id)
        if not begins and before[-1].day >= day:
            return
        fills = self._fills(name, schedule, day)
        held = {
            symbol: position
            for symbol, position in self._execution.ledger.get_positions_for_strategy(name).items()
            if position.quantity
        }
        bars = {symbol: await self._bar(symbol, day) for symbol in sorted({*held, *(fill.symbol for fill in fills)})}
        self._allocator.update_account_equity(await self._equity.get_equity())
        self._save(name, schedule, day, bars, fills, before=None if begins else before)

    def _save(
        self,
        name: str,
        schedule: MorningSchedule,
        day: date,
        bars: Mapping[str, _Bar],
        fills: list[_Fill],
        *,
        before: list[Session] | None,
    ) -> None:
        """Judge the day, save it, and do what follows. Nothing in here waits, so no fill can come in between."""
        release = self._releases.trading[name].release
        capital = float(self._allocator.get_capital_summary(name).allocated)
        if capital <= 0:
            msg = f"it has no capital: {capital}"
            raise ValueError(msg)
        totals = self._totals(name, bars)
        conn = self._state.get_connection()
        if before is None:
            with conn:
                self._records.replace_prompts(name)  # resuming it was the answer
                self._records.add_session(name, release.release_id, Session(day, capital, totals, begins=True))
            if self._sizes.factor(name) != _ONE:
                self._full_size_again(name, "the measuring began anew")
            self._sizes.forget_closed(name, self._open_symbols(name))
            logger.info("The drift check of '%s' measures from the close of %s on", name, day, extra=_DOMAIN)
            return

        rule = self._config.drift.rule(name)
        halved = self._sizes.factor(name) != _ONE
        value = self._return(name, before[-1], totals)
        begin = max(index for index, session in enumerate(before) if session.begins)
        measured = [(session.day, session.daily_return or 0.0) for session in before[begin + 1 :]]
        fall = fall_now(before[begin].day, [*measured, (day, value)])
        can_open = self._releases.why_no_entry(name, self._state) is None and not halved
        session = Session(day, capital, totals, daily_return=value, could_open=can_open)
        limits = self._limits[name]
        with conn:
            self._records.add_costs(name, release.release_id, self._costs(name, day, bars, fills))
            session = self._with_signs(name, schedule, before, session)
            standing = replace(before[-1].standing, halved=halved)
            step = advance(
                standing,
                fall.now,
                limits or _NO_LIMITS,
                signs=bool(session.signs),
                automatic=rule.drift_action == "automatic",
                pause_at=rule.pause_at_fall_pct / 100 if rule.pause_at_fall_pct is not None else None,
            )
            session = replace(
                session,
                fall=fall.now,
                highest_on=fall.since,
                limits=(limits.look, limits.act) if limits is not None else None,
                level=step.level,
                standing=step.standing,
            )
            highest = next(row for row in [*before[begin:], session] if row.day == fall.since)
            lost = sum(highest.totals.values()) - sum(totals.values())
            reason = self._reason(session, fall, step, lost=lost, smaller=halved)
            # Before it is saved: after a crash the check is made again, and finds the strategy paused.
            paused = step.pause and self._pause(name, fall, limits, rule.pause_at_fall_pct)
            begins_half = step.standing.halved and not halved and not step.pause
            done = self._done(name, paused=paused, begins_half=begins_half)
            self._records.add_session(name, release.release_id, session)
            if begins_half:
                self._records.change_size(name, Decimal(str(HALF)), f"fall of {fall.now:.1%}")
            if step.prompt or paused:
                self._records.ask(name, release.release_id, day, step.level, reason, done or None)
        if begins_half:
            self._sizes.set_factor(name, Decimal(str(HALF)))
        elif halved and not step.standing.halved:
            self._full_size_again(name, "half of the fall is made up")
        self._sizes.forget_closed(name, self._open_symbols(name))
        logger.info(
            "Drift check of '%s' for %s: %s. Fall %.1f%%%s%s",
            name,
            day,
            step.level.name.lower().replace("_", " "),
            fall.now * 100,
            f", limits {limits.look:.1%} and {limits.act:.1%}" if limits is not None else "",
            f". {'. '.join(session.signs)}" if session.signs else "",
            extra=_DOMAIN,
        )
        if step.prompt or paused or begins_half:
            self._tell(name, reason, done, critical=paused)

    # ── Figures ──────────────────────────────────────────────────────────

    def _totals(self, name: str, bars: Mapping[str, _Bar]) -> dict[str, float]:
        """What each symbol earned since the strategy first traded, after commissions, at the closes of *bars*."""
        base = self._config.risk.base_currency
        prices = {symbol: Decimal(str(bar.close)) for symbol, bar in bars.items()}
        totals: defaultdict[str, Decimal] = defaultdict(Decimal, self._records.taken(name, base))
        for symbol, profit in self._execution.ledger.open_profit(name, base, prices).items():
            totals[symbol] += profit
        return {symbol: float(total) for symbol, total in totals.items()}

    def _return(self, name: str, last: Session, totals: Mapping[str, float]) -> float:
        """The result since the *last* check as a share of the capital, as if every position had its full size."""
        earned = sum(
            (total - last.totals.get(symbol, 0.0)) / float(self._sizes.share(name, symbol))
            for symbol, total in totals.items()
        )
        return max(earned / last.capital, -1.0)

    def _with_signs(self, name: str, schedule: MorningSchedule, before: list[Session], session: Session) -> Session:
        """The *session* with its other signs (R94)."""
        release = self._releases.trading[name].release
        expected = release.expected
        if expected is None:
            return session
        rows = [row for row in [*before, session] if row.daily_return is not None]
        signs: list[str | None] = []

        window = rows[-TRADE_SESSIONS:]
        if (
            len(window) == TRADE_SESSIONS
            and all(row.could_open for row in window)
            and session.day - window[0].day <= _LONGEST_WINDOW
        ):
            zone = schedule.market.zone
            since = schedule.market.at(window[0].day, time())
            times = self._records.closing_times(name, release.release_id, since)
            closings = {(symbol, day) for symbol, at in times if (day := at.astimezone(zone).date()) <= session.day}
            signs.append(trades_sign(len(closings), expected.closings))

        signs.append(slippage_sign(self._records.costs(name, release.release_id)))

        scored = [row for row in rows if row.score is not None]
        if session.day - (scored[-1].day if scored else before[0].day) >= _SCORE_EVERY:
            score = score_with(expected.returns, [row.daily_return or 0.0 for row in rows])
            session = replace(session, score=score)
            scored.append(session)
        if scored and (score := scored[-1].score) is not None and score < _LEAST_SCORE:
            signs.append(f"with its days in trading, its confidence score is {score:.0%} and should be at least 80%")
        return replace(session, signs=[sign for sign in signs if sign is not None])

    def _fills(self, name: str, schedule: MorningSchedule, day: date) -> list[_Fill]:
        """The fills of *day* that can be compared with a price of the backtest, one for each order."""
        market = schedule.market
        opens = market.at(day, market.opens)
        found: defaultdict[int, list[tuple[str, str, float, float]]] = defaultdict(list)
        for symbol, perm_id, side, quantity, price in self._records.fills(
            name, market.at(day, time()), market.at(day + timedelta(days=1), time())
        ):
            found[perm_id].append((symbol, side, quantity, price))
        fills: list[_Fill] = []
        for perm_id, parts in found.items():
            order = self._execution.find_order(perm_id=perm_id) if perm_id > 0 else None
            if order is None or order.exit_reason in _NOT_ITS_DECISION or order.created_at is None:
                continue
            is_stop = bool(order.parent_id) and order.order_type == "STP" and bool(order.aux_price)
            if not is_stop and (order.parent_id or datetime.fromisoformat(order.created_at) >= opens):
                continue
            waited = not order.parent_id and order.order_type in STOP_ENTRY_TYPES and bool(order.aux_price)
            shares = sum(quantity for _, _, quantity, _ in parts)
            fills.append(
                _Fill(
                    perm_id=perm_id,
                    symbol=parts[0][0],
                    side=1 if parts[0][1] == "BUY" else -1,
                    price=sum(quantity * price for _, _, quantity, price in parts) / shares,
                    stop=order.aux_price if is_stop or waited else None,
                )
            )
        return fills

    def _costs(self, name: str, day: date, bars: Mapping[str, _Bar], fills: list[_Fill]) -> list[OrderCost]:
        """What each fill cost against the open, or against the price that an order waited for, unless the day opened beyond it."""
        expected = self._releases.trading[name].release.expected
        if expected is None:
            return []
        costs: list[OrderCost] = []
        for fill in fills:
            opened = bars[fill.symbol].open
            reference = opened
            if fill.stop is not None:
                reference = max(fill.stop, opened) if fill.side > 0 else min(fill.stop, opened)
            cost = fill.side * (fill.price - reference) / reference * 10_000
            costs.append(OrderCost(fill.perm_id, fill.symbol, day, reference, fill.price, cost, expected.slippage_bps))
        return costs

    async def _bar(self, symbol: str, day: date) -> _Bar:
        """IBKR's daily bar of *day*, which must be final."""
        if (symbol, day) not in self._bars:
            answer = await self._requests.daily_bars(self._execution.contract(symbol).to_ibapi_contract(), 5)
            found = next((bar for bar in answer if bar["timestamp"].date() == day), None)
            if found is None or not (found["open"] > 0 and found["close"] > 0):
                msg = f"IBKR has no daily bar of {symbol} for {day}"
                raise _MissingPriceError(msg)
            for known in [key for key in self._bars if key[1] < day - timedelta(days=7)]:
                del self._bars[known]
            self._bars[symbol, day] = _Bar(found["open"], found["close"])
        return self._bars[symbol, day]

    # ── What follows ─────────────────────────────────────────────────────

    def _pause(self, name: str, fall: Fall, limits: Limits | None, pause_at_pct: float | None) -> bool:
        """Pause the strategy unless it does not trade anyway. Returns whether this did it."""
        record = self._state.strategy_records().get(name)
        reached = f"{pause_at_pct:g}%" if pause_at_pct is not None else f"{limits.act:.1%}" if limits else "its limit"
        if pause_at_pct is not None and limits is not None:
            reached = f"{min(pause_at_pct / 100, limits.act):.1%}"
        reason = f"{DRIFT_PAUSE}fall of {fall.now:.1%}, limit {reached}"
        if record is None:
            return False
        if record.state == "active":
            self._state.transition_state(name, "paused", reason=reason)
        elif not (record.goes_on_at_start and self._state.pause_at_start(name, reason)):
            return False
        task = asyncio.create_task(self._withdraw(name), name=f"withdraw_{name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _withdraw(self, name: str) -> None:
        """Cancel the entries of a strategy that was just paused."""
        try:
            left = await self._execution.withdraw_entries(name)
        except Exception:
            logger.critical("The entries of '%s' could not be cancelled", name, exc_info=True, extra=_DOMAIN)
            left = ["at least one symbol"]
        if left:
            text = (
                f"'{name}' is paused, but IBKR did not confirm that its entry orders in {', '.join(left)} are "
                "cancelled, so they may still fill. Check them in TWS"
            )
            logger.critical(text, extra=_DOMAIN)
            self._notify("CRITICAL", "drift", text, name)

    def _full_size_again(self, name: str, reason: str) -> None:
        with self._state.get_connection():
            self._records.change_size(name, _ONE, reason)
        self._sizes.set_factor(name, _ONE)
        if self._releases.trading[name].release.form.kind == "universe":
            self._sizes.fill_up(name)
        text = f"New positions of '{name}' have their full size again: {reason}"
        logger.info(text, extra=_DOMAIN)
        self._notify("INFO", "drift", text, name)

    def _reason(self, session: Session, fall: Fall, step: Step, *, lost: float, smaller: bool) -> str:
        """Why the operator is asked, in full sentences. *lost* is in money, and *smaller* means half size."""
        parts: list[str] = []
        if (
            session.limits is not None and Limits(*session.limits).level(fall.now) is not Level.AS_EXPECTED
        ) or step.pause:
            base = self._config.risk.base_currency
            text = (
                f"It has fallen {fall.now:.1%} from its highest point on {fall.since:%d %B %Y} and lost {lost:,.0f} "
                f"{base} since. It works with {session.capital:,.0f} {base}"
            )
            if smaller:
                text += ". The percentage counts positions of half size as if they were whole"
            if session.limits is not None:
                shares = self._config.drift.look_share, self._config.drift.act_share
                often = next(
                    (
                        share
                        for limit, share in reversed(list(zip(session.limits, shares, strict=True)))
                        if fall.now >= limit
                    ),
                    None,
                )
                if often is not None:
                    text += f". Of 100 strategies that still work, only {often * 100:g} would fall this far in a year"
            parts.append(text)
        parts += [sign[0].upper() + sign[1:] for sign in session.signs]
        return ". ".join(parts)

    def _done(self, name: str, *, paused: bool, begins_half: bool) -> str:
        """What Atlas did by itself."""
        if paused:
            return "It is paused and opens nothing. Its stop-loss, target and closing rule go on"
        if not begins_half:
            return ""
        text = "Its new positions get half their size until half of the fall is made up"
        largest = self._largest_size_lately(name)
        if largest is not None and largest * HALF < 1:
            text += ". Half of its last size is less than one share, so it opens nothing until then"
        return text

    def _largest_size_lately(self, name: str) -> float | None:
        """The most shares that it wanted of a symbol lately, or ``None`` if it wanted nothing yet."""
        is_universe = self._releases.trading[name].release.form.kind == "universe"
        return self._state.history.largest_target(name, 50 if is_universe else 1)

    def _tell(self, name: str, reason: str, done: str, *, critical: bool) -> None:
        advice = (
            "Decide on the Overview of the dashboard: keep trading, or change it"
            if critical
            else "Decide on the Overview of the dashboard: keep trading, pause it, or change it"
        )
        text = ". ".join(part for part in (reason, done, advice) if part)
        logger.warning("'%s': %s", name, text, extra=_DOMAIN)
        self._notify("CRITICAL" if critical else "HIGH", "drift", text, name)

    def _notify(self, severity: Any, event: Any, text: str, name: str | None) -> None:
        if self._notifier is not None:
            with contextlib.suppress(OSError, RuntimeError):
                self._notifier.notify(severity, event, text, name)

    # ── Helpers ──────────────────────────────────────────────────────────

    def _open_symbols(self, name: str) -> set[str]:
        positions = self._execution.ledger.get_positions_for_strategy(name).items()
        return {symbol for symbol, position in positions if position.quantity}

    def _schedule_of(self, name: str) -> MorningSchedule:
        market = self._config.execution.market_of(self._releases.trading[name].release.form.symbols[0])
        return self._schedules[market.name]


def _final(schedule: MorningSchedule, day: date) -> datetime:
    """From then on, IBKR has the final daily bar of *day*."""
    return schedule.market.at(day, schedule.market.bar_final) + AFTER_FINAL_BAR

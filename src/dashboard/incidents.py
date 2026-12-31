"""The incident reports: what should have happened, and what did (R52 to R54).

A report belongs to an account and a trading day. This module collects the rows
of the databases and the log, runs the checks of ``src/core/incident_checks.py``
on them and keeps the findings in ``dashboard.sqlite``. It only reads what
Atlas wrote.

A thread looks again after each morning run, after the close of the last market
and when a comparison with the backtest has finished. A day is looked at until
its comparison is there, at most for 5 sessions back.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.core import incident_checks as checks
from src.core.errors import ConfigurationError
from src.core.markets import LONDON, US
from src.core.order_rules import is_due
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard.actions import ActionRefused
from src.dashboard.comparer import COMPARED_MODES, release_names
from src.dashboard.log_lines import hide_account_numbers, read_log_records
from src.dashboard.own_db import NewFinding
from src.dashboard.price_data import READ_ERRORS, PriceDataError, real_bars, sessions
from src.dashboard.settings import check_account
from src.dashboard.signal_words import reason_words
from src.dashboard.signals import read_history
from src.dashboard.store import read_holdings, table_rows
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from zoneinfo import ZoneInfo

    from src.core.config import SystemConfig
    from src.core.markets import Market
    from src.core.releases import Release
    from src.core.types import NotifierProtocol
    from src.dashboard.own_db import OwnDatabase
    from src.dashboard.settings import Account
    from src.dashboard.signals import History
    from src.dashboard.store import Holdings
    from src.dashboard.trading_process import ProcessView, TradingProcess


__all__: list[str] = ["DAYS_BACK", "IncidentKeeper", "scrub"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

DAYS_BACK = 5
"""Sessions that are looked at again."""
_LOOK_SECONDS = 5.0
_AFTER_DEADLINE = timedelta(minutes=5)
"""A morning run that began just before the deadline may still write."""
_STALE = timedelta(minutes=5)
_MARKER_DAYS = 14
_CONTEXT = timedelta(minutes=2)
_CONTEXT_LINES = 40
_PROBLEM_LEVELS = frozenset({"WARNING", "ERROR", "CRITICAL"})
_UNREADABLE = (sqlite3.Error, OSError, ValueError, TypeError, ArithmeticError, KeyError)
_TELEGRAM = re.compile(r"https?://api\.telegram\.org\S*|\bbot\d+:[A-Za-z0-9_-]+|\b\d{6,}:[A-Za-z0-9_-]{30,}")
_SECRET = re.compile(r"(?i)\b(token|secret|password|api_?key)\s*[=:]\s*\S+")


def scrub(text: str) -> str:
    """*text* without account numbers, addresses of Telegram and secrets."""
    text = _TELEGRAM.sub("(address left out)", text)
    text = _SECRET.sub(lambda found: f"{found[1]}=(left out)", text)
    return hide_account_numbers(text)


@dataclass
class _Strategy:
    """A release of the portfolio, as far as the checks need it."""

    name: str
    release: Release
    market: Market
    first_active: datetime | None = None


@dataclass
class _Account:
    """What was read once for all days of an account."""

    account: Account
    config: SystemConfig
    view: ProcessView
    strategies: list[_Strategy]
    history: History
    holdings: Holdings
    transitions: list[tuple[str, str, str | None, datetime]]
    events: list[checks.RiskEvent]
    booked_outside: list[datetime]
    problems: list[str]
    audit_ok: bool = True
    state_ok: bool = True

    @property
    def markets(self) -> list[Market]:
        return list(dict.fromkeys(strategy.market for strategy in self.strategies)) or [US]


@dataclass(frozen=True)
class _Day:
    """What the checks of one day share."""

    day: date
    states: dict[str, checks.StateFact]
    events: list[checks.RiskEvent]
    log: list[checks.LogRow]
    runs: list[checks.Run]
    books: list[checks.Finding]
    closed: bool
    start: datetime
    end: datetime


class IncidentKeeper:
    """``make`` writes the reports of an account, ``tick`` does so when it is time, and ``start`` in a thread."""

    def __init__(
        self,
        trading: Mapping[str, TradingProcess],
        database: OwnDatabase,
        *,
        time_zone: ZoneInfo,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._trading = trading
        """By trading mode."""
        self._database = database
        self._time_zone = time_zone
        self._now = now
        self._lock = threading.RLock()
        self._seen: dict[str, tuple[object, ...]] = {}
        self._notifier: NotifierProtocol | None = None
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None

    # ── The thread ───────────────────────────────────────────────────────

    def start(self, notifier: NotifierProtocol | None) -> None:
        """Work until ``close``. *notifier* sends the alert of a serious finding of the comparison."""
        self._notifier = notifier
        self._quit.clear()
        self._thread = threading.Thread(target=self._work, name="incidents", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._quit.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def _work(self) -> None:
        while not self._quit.is_set():
            self.tick()
            self._quit.wait(_LOOK_SECONDS)

    def tick(self) -> None:
        """Make the reports of each account if something happened since the last look."""
        for mode, process in self._trading.items():
            if mode not in COMPARED_MODES:
                continue
            try:
                view = process.look()
                if view.live is not None and view.live.busy_until is not None:
                    continue  # around a morning run nothing else should work
                seen = self._signature(mode)
                if self._seen.get(mode) != seen:
                    with self._lock:
                        self._make(process, view, asked=False)
                    self._seen[mode] = seen
                self._tell(process.account)
            except ConfigurationError:
                logger.warning("The config of %s cannot be read, so no report is made", mode, exc_info=True)
            except Exception:
                logger.exception("The incident report of %s failed, and goes on", mode, extra=_DOMAIN)

    def _signature(self, mode: str) -> tuple[object, ...]:
        """Changes after each morning run, after each close and with each comparison."""
        now = self._now()
        passed = []
        for market in (US, LONDON):
            day = now.astimezone(market.zone).date()
            passed.append((day, now >= market.at(day, market.latest_deadline) + _AFTER_DEADLINE))
            passed.append((day, now >= market.at(day, market.bar_final)))
        return (*passed, self._database.newest_comparison(mode))

    def _tell(self, account: Account) -> None:
        """One alert for each serious finding of the comparison, once also over a restart."""
        if self._notifier is None:
            return
        for found in self._database.incidents(account.mode, open_only=True):
            if found.check != checks.Check.BACKTEST.value or not found.serious or found.told_at is not None:
                continue
            day = date.fromisoformat(found.day)
            self._notifier.notify(
                "CRITICAL",
                "incident",
                f"{account.label.capitalize()} trading, {found.strategy} {found.symbol}, {day.day} {day:%B %Y}: "
                f"{found.happened} See Incidents on the dashboard.",
                found.strategy,
            )
            self._database.mark_incident_told(found.id)

    # ── Making reports ───────────────────────────────────────────────────

    def make(self, mode: str) -> str:
        """Make the reports of the last sessions at once, as the button asks. Raises ``ActionRefused``."""
        if mode not in COMPARED_MODES or mode not in self._trading:
            msg = "A dry run gets no incident reports, because its fills are invented."
            raise ActionRefused(msg)
        process = self._trading[mode]
        view = process.look()
        if view.live is not None and view.live.busy_until is not None:
            until = view.live.busy_until.astimezone(self._time_zone)
            msg = f"No report is made around a morning run. Try again after {until:%H:%M}."
            raise ActionRefused(msg)
        try:
            with self._lock:
                days = self._make(process, view, asked=True)
        except ConfigurationError as exc:
            msg = f"No report can be made. {exc}"
            raise ActionRefused(msg) from exc
        except sqlite3.Error as exc:
            msg = "The report could not be saved. The database of the dashboard may be in use or damaged."
            raise ActionRefused(msg) from exc
        return f"The reports of {days} day{'' if days == 1 else 's'} are made."

    def _make(self, process: TradingProcess, view: ProcessView, *, asked: bool) -> int:
        account = process.account
        config = check_account(account.config_path)
        data = self._read(account, config, view)
        now = self._now()
        today = now.astimezone(US.zone).date()
        days, after, calendar_ok = self._days(data.markets, today)
        first = self._first_activity(data)
        if first is not None:
            days = [day for day in days if day >= first]
        elif not data.problems:
            days = [today] if asked else []
        first_run_over = min(market.at(today, market.latest_deadline) for market in data.markets) + _AFTER_DEADLINE
        if not asked and days and days[-1] == today and now < first_run_over:
            days = days[:-1]  # its morning run is still to come
        days = days[-DAYS_BACK:]
        stored = {report.day: report for report in self._database.reports(account.mode, limit=DAYS_BACK * 4)}
        made = 0
        for number, day in enumerate(days):
            newest = number == len(days) - 1
            old = stored.get(day.isoformat())
            if not asked and not newest and old is not None and old.complete:
                continue
            report, complete = self._report(data, day, after.get(day), newest=newest, calendar_ok=calendar_ok)
            self._database.save_report(
                account.mode,
                day.isoformat(),
                [_kept(found, day) for found in report.findings],
                judged=[check.value for check in report.judged],
                notes=[scrub(note) for note in report.notes],
                complete=complete,
            )
            made += 1
        self._older_differences(data, days[0] if days else today)
        return made

    def _older_differences(self, data: _Account, first_looked_at: date) -> None:
        """Incidents for unexplained differences of days that are not looked at any more.

        A comparison can find one late, and only a solved incident ends its block of the step to live.
        """
        mode = data.account.mode
        known = {item.key for item in self._database.incidents(mode)}
        new: list[tuple[str, NewFinding]] = []
        for strategy in data.strategies:
            stored = self._database.comparisons(mode, strategy.release.release_id)
            good = [item for item in stored if item.first_day is not None]
            newest = max(good, key=lambda item: item.last_day, default=None)
            if newest is None:
                continue
            older = {
                day for item in newest.differences if (day := date.fromisoformat(str(item["day"]))) < first_looked_at
            }
            for day in sorted(older):
                for found in checks.backtest_findings(day, strategy.name, newest.differences):
                    kept = _kept(found, day)
                    if kept.key not in known:
                        new.append((day.isoformat(), kept))
        if new:
            self._database.add_incidents(mode, new)

    def _days(self, markets: list[Market], today: date) -> tuple[list[date], dict[date, date], bool]:
        """The last sessions until today, the session after each, and whether the calendar of the exchange told it."""
        start, end = today - timedelta(days=30), today + timedelta(days=10)
        calendar_ok = True
        try:
            found = sessions(start, end, markets)
        except PriceDataError as exc:
            logger.warning("The days of the reports are weekdays, without holidays: %s", exc, extra=_DOMAIN)
            calendar_ok = False
            every = (start + timedelta(days=number) for number in range((end - start).days + 1))
            found = [day for day in every if day.weekday() < 5]  # noqa: PLR2004
        after = dict(pairwise(found))
        return [day for day in found if day <= today], after, calendar_ok

    def _first_activity(self, data: _Account) -> date | None:
        moments = [moment for _, _, _, moment in data.transitions]
        moments += [entry.at for entry in data.history.entries]
        return min(moments).astimezone(US.zone).date() if moments else None

    # ── Reading ──────────────────────────────────────────────────────────

    def _read(self, account: Account, config: SystemConfig, view: ProcessView) -> _Account:
        problems: list[str] = []
        history = read_history(account)
        audit_problems = [p for p in history.problems if "cannot be read" in p and account.audit_db.name in p]
        state_problems = [p for p in history.problems if "cannot be read" in p and account.state_db.name in p]
        problems += [p for p in history.problems if "cannot be read" in p]
        holdings = read_holdings(account)
        for problem in holdings.problems:
            problems.append(problem)
            (audit_problems if account.audit_db.name in problem else state_problems).append(problem)

        def rows(path: Path, table: str, query: str, into: list[str]) -> list[tuple[Any, ...]]:
            try:
                return table_rows(path, table, query)
            except _UNREADABLE as exc:
                problem = f"{path.name} cannot be read: {exc}"
                into.append(problem)
                problems.append(problem)
                return []

        transitions = []
        events = []
        booked: list[datetime] = []
        try:
            transitions = [
                (str(name), str(state), None if reason is None else str(reason), _moment(at))
                for name, state, reason, at in rows(
                    account.audit_db,
                    "strategy_transitions",
                    "SELECT strategy_name, to_state, reason, timestamp FROM strategy_transitions ORDER BY id",
                    audit_problems,
                )
            ]
            events = [
                checks.RiskEvent(int(number), _moment(at), str(name), str(symbol), str(kind), scrub(str(reason)))
                for number, at, name, symbol, kind, reason in rows(
                    account.state_db,
                    "risk_events",
                    "SELECT id, timestamp, strategy_name, symbol, event_type, reason FROM risk_events "
                    "ORDER BY id DESC LIMIT 2000",
                    state_problems,
                )
            ]
            booked = [
                _moment(at)
                for (at,) in rows(
                    account.state_db,
                    "outside_executions",
                    "SELECT booked_at FROM outside_executions ORDER BY booked_at DESC LIMIT 500",
                    state_problems,
                )
            ]
        except (ValueError, TypeError) as exc:
            problem = f"A record of {account.label} trading cannot be read: {exc}"
            problems.append(problem)
            audit_problems.append(problem)
            state_problems.append(problem)
        strategies = []
        for name in release_names(config):
            try:
                release = ReleaseStore.for_mode(account.releases_db, account.mode).get(name)
                market = config.execution.market_of(release.form.symbols[0])
            except (ReleaseError, IndexError, *_UNREADABLE) as exc:
                problems.append(f"The release of {name} cannot be read: {exc}")
                continue
            activations = (at for found, state, _, at in transitions if found == name and state == "active")
            strategies.append(_Strategy(name, release, market, next(activations, None)))
        return _Account(
            account,
            config,
            view,
            strategies,
            history,
            holdings,
            transitions,
            events,
            booked,
            [scrub(problem) for problem in dict.fromkeys(problems)],
            audit_ok=not audit_problems,
            state_ok=not state_problems,
        )

    # ── One day ──────────────────────────────────────────────────────────

    def _report(
        self, data: _Account, day: date, following: date | None, *, newest: bool, calendar_ok: bool
    ) -> tuple[checks.Report, bool]:
        """The findings of *day* and whether the comparison of that day was there."""
        account, zone, now = data.account, self._time_zone, self._now()
        start = datetime.combine(day, time(), US.zone).astimezone(UTC)
        last = following or day + timedelta(days=1)
        end = min(datetime.combine(last, time(), US.zone).astimezone(UTC), now)
        notes: list[str] = []

        log, runs, log_ok = self._log_of(data, start, end, notes)

        states = _states(data.transitions, min(end, now))
        day_events = [event for event in data.events if start <= event.at < end]
        closes = {strategy.name: strategy.market.at(day, strategy.market.bar_final) for strategy in data.strategies}
        closed = now >= max(closes.values(), default=US.at(day, US.bar_final))

        findings: list[checks.Finding] = checks.records_findings(data.problems)
        judged = {checks.Check.RECORDS}

        books = checks.books_findings(day_events, data.booked_outside, log, zone)
        if data.state_ok:
            findings += books
            judged.add(checks.Check.BOOKS)
        if data.audit_ok:
            seen = _Day(day, states, day_events, log, runs, books, closed, start, end)
            findings += self._of_records(data, seen, newest=newest, calendar_ok=calendar_ok, judged=judged, notes=notes)
        if data.state_ok and data.audit_ok and newest:
            findings += checks.protection_findings(*self._protection(data), log, zone)
            judged.add(checks.Check.PROTECTION)

        complete = self._backtest(data, day, findings, judged, notes)

        silent = None
        beat = data.holdings.heartbeat
        allowed = max(_STALE, timedelta(seconds=10 * data.config.storage.heartbeat_interval_sec))
        # One that answers is alive, also just after the PC woke up, before its next sign is written.
        if newest and data.view.running and data.view.live is None and beat is not None and now - beat > allowed:
            silent = beat
        if data.state_ok and log_ok:
            findings += checks.process_findings(start, end, runs, day_events, log, zone, silent_since=silent)
            judged.add(checks.Check.PROCESS)

        findings, left_out = checks.log_findings(log, findings, zone)
        if log_ok:
            judged.add(checks.Check.LOG)
        if left_out:
            notes.append(f"{left_out} more kinds of warnings are in the log and are not listed here.")
        findings = [self._with_context(account, found) for found in findings]
        return checks.Report(findings, frozenset(judged), notes), complete

    def _log_of(
        self, data: _Account, start: datetime, end: datetime, notes: list[str]
    ) -> tuple[list[checks.LogRow], list[checks.Run], bool]:
        """The warnings of the part, the runs of Atlas, and whether the log was read whole."""
        lines = read_log_records(data.account.log_file, start, end, levels=_PROBLEM_LEVELS)
        # Up to now: a run of this day often ends on a later day.
        markers = read_log_records(
            data.account.log_file, start - timedelta(days=_MARKER_DAYS), self._now(), starting=checks.RUN_MARKERS
        )
        log = [checks.LogRow(at, level, scrub(message)) for at, level, message in lines.lines]
        marks = [checks.LogRow(at, level, message) for at, level, message in markers.lines]
        markers_ok = markers.problem is None and not markers.cut
        log_ok = lines.problem is None and not lines.cut and markers_ok
        if problem := lines.problem:
            notes.append(f"{problem} The log and the process were not checked completely.")
        elif lines.cut or markers.cut:
            notes.append("The log of this day is too large to read whole, so findings of the log may be missing.")
        # With lines of a start or an end missing, a run could look as if it had crashed.
        runs = checks.runs_from_log(marks, running=data.view.running) if markers_ok else []
        if not marks and log_ok:
            notes.append("The log does not tell when Atlas started and stopped.")
        return log, runs, log_ok

    def _of_records(
        self,
        data: _Account,
        seen: _Day,
        *,
        newest: bool,
        calendar_ok: bool,
        judged: set[checks.Check],
        notes: list[str],
    ) -> list[checks.Finding]:
        """The checks of the signals, states and orders of one day."""
        zone, now = self._time_zone, self._now()
        day, states, events, log = seen.day, seen.states, seen.events, seen.log
        signals, orders = self._signals_and_orders(data, day)
        findings: list[checks.Finding] = []
        due, basis = self._due(data, day, calendar_ok=calendar_ok)
        if not basis:
            notes.append("Atlas cannot tell whether the market was open on this day, so missing runs were not checked.")
        else:
            findings += checks.run_findings(day, due, signals, seen.runs, states, events, log, zone)
            judged.add(checks.Check.RUN)
            if newest and any(now < item.deadline + _AFTER_DEADLINE for item in due):
                notes.append("A morning run of this day is still to come.")
                judged.discard(checks.Check.RUN)
        findings += checks.start_findings(
            [strategy.name for strategy in data.strategies],
            states,
            self._not_started(data, states, seen.runs, seen.start, seen.end),
            log,
            seen.books,
            zone,
            start=seen.start,
        )
        findings += checks.signal_findings(signals, states, events, log, zone, closed=seen.closed)
        partly = {order.symbol for order in orders if order.filled < order.quantity}
        bars = self._bars(data, day, partly)
        findings += checks.order_findings(orders, bars, log, zone, closed=seen.closed)
        if any((o.limit_price or o.entry_stop) and o.symbol not in bars for o in orders if o.filled < o.quantity):
            notes.append("The prices of this day are not stored yet, so no distance to a limit is shown.")
        judged |= {checks.Check.START, checks.Check.SIGNAL_TO_ORDER, checks.Check.ORDER_TO_FILL}
        return findings

    def _signals_and_orders(self, data: _Account, day: date) -> tuple[list[checks.SignalFact], list[checks.OrderFact]]:
        zones = {strategy.name: strategy.market.zone for strategy in data.strategies}

        def of_day(moment: datetime, name: str) -> bool:
            return moment.astimezone(zones.get(name, US.zone)).date() == day

        signals: list[checks.SignalFact] = []
        orders: dict[int, checks.OrderFact] = {}
        for entry in sorted(data.history.entries, key=lambda entry: entry.at):
            found = entry.signal
            if found is not None and of_day(found.at, found.strategy_name):
                signals.append(
                    checks.SignalFact(
                        found.at,
                        found.strategy_name,
                        found.symbol,
                        found.signal,
                        found.target_quantity,
                        found.outcome,
                        None if found.reason is None else scrub(reason_words(found.reason)),
                        has_order=any(not order.protects for order in entry.orders),
                        entry_block=None if found.entry_block is None else scrub(reason_words(found.entry_block)),
                    )
                )
            for order in entry.orders:
                if not order.protects and of_day(order.created, order.strategy_name):
                    orders[order.number] = checks.OrderFact(
                        order.created,
                        order.order_id,
                        order.strategy_name,
                        order.symbol,
                        order.action,
                        order.quantity,
                        order.filled,
                        order.status,
                        order.limit_price,
                        None if order.text is None else scrub(reason_words(order.text)),
                        order.error_code,
                        entry_stop=order.stop_price if order.waits_for_level else None,
                    )
        return signals, [orders[number] for number in sorted(orders)]

    def _due(self, data: _Account, day: date, *, calendar_ok: bool) -> tuple[list[checks.Due], bool]:
        """The strategies that were to run on *day*, and whether that could be told."""
        if not calendar_ok:
            return [], False
        due = []
        now = self._now()
        for strategy in data.strategies:
            market = strategy.market
            times = data.config.execution.markets.of(market)
            run_at = market.at(day, time.fromisoformat(times.run))
            deadline = market.at(day, time.fromisoformat(times.deadline))
            try:
                before = sessions(day - timedelta(days=40), day, [market])
            except PriceDataError:
                return [], False
            if (
                day not in before
                or strategy.first_active is None
                or strategy.first_active >= deadline
                or now < deadline + _AFTER_DEADLINE
                or not is_due(
                    strategy.release.form.schedule,
                    day,
                    weekly_day=data.config.execution.weekly_rebalance_day,
                    past_sessions=[session for session in before if session < day],
                )
            ):
                continue
            due.append(checks.Due(strategy.name, market.city, run_at, deadline))
        return due, True

    def _not_started(
        self,
        data: _Account,
        states: Mapping[str, checks.StateFact],
        runs: list[checks.Run],
        start: datetime,
        end: datetime,
    ) -> set[str]:
        """Those without a state although Atlas started with them in the portfolio."""
        missing = {strategy.name for strategy in data.strategies if strategy.name not in states}
        started = [run.started for run in runs if start <= run.started < end]
        file = data.account.portfolio_file
        if not missing or not started or file is None:
            return set()
        try:
            changed = datetime.fromtimestamp(file.stat().st_mtime, UTC)
        except OSError:
            return set()
        # A change since the last start waits for a restart.
        return missing if changed <= max(started) else set()

    def _bars(self, data: _Account, day: date, symbols: set[str]) -> dict[str, checks.DayBar]:
        if not symbols:
            return {}
        store = ParquetStore(Path(data.config.storage.historical_data_path).resolve())
        found = {}
        for symbol in symbols:
            try:
                stored = store.read(symbol, "STK", "1 day")
                if stored is None:
                    continue
                for stamp, row in real_bars(stored).iterrows():
                    if stamp.date() == day:
                        found[symbol] = checks.DayBar(float(row["open"]), float(row["low"]), float(row["high"]))
            except (*_UNREADABLE, *READ_ERRORS):
                logger.warning("The prices of %s cannot be read", symbol, exc_info=True, extra=_DOMAIN)
        return found

    def _protection(self, data: _Account) -> tuple[list[checks.PositionFact], list[checks.ProtectionFact], set[str]]:
        positions = [
            checks.PositionFact(item.strategy_name, item.symbol, item.quantity) for item in data.holdings.positions
        ]
        orders = [
            checks.ProtectionFact(
                item.strategy_name,
                item.symbol,
                item.action,
                item.order_type,
                item.remaining,
                item.protects,
            )
            for item in data.holdings.orders
        ]
        exempt = {
            strategy.name
            for strategy in data.strategies
            if strategy.release.form.kind == "universe" and not strategy.release.form.brackets
        }
        return positions, orders, exempt

    def _backtest(
        self,
        data: _Account,
        day: date,
        findings: list[checks.Finding],
        judged: set[checks.Check],
        notes: list[str],
    ) -> bool:
        """Add the differences of the stored comparisons. Whether that of *day* is there for every strategy."""
        complete = True
        for strategy in data.strategies:
            stored = self._database.comparisons(data.account.mode, strategy.release.release_id)
            good = [item for item in stored if item.problem is None]
            newest = max(good, key=lambda item: item.last_day, default=None)
            if newest is not None and newest.last_day >= day.isoformat():
                findings += [
                    replace(found, happened=scrub(found.happened), why=scrub(found.why))
                    for found in checks.backtest_findings(day, strategy.name, newest.differences)
                ]
                continue
            activity = any(
                entry.strategy_name == strategy.name and entry.at.astimezone(strategy.market.zone).date() <= day
                for entry in data.history.entries
            )
            complete = complete and not activity
        if complete:
            judged.add(checks.Check.BACKTEST)
        elif data.strategies:
            notes.append("The comparison with the backtest of this day is not there yet.")
        return complete

    def _with_context(self, account: Account, found: checks.Finding) -> checks.Finding:
        """Where no rule explains a finding, the lines of the log around it are shown (R52)."""
        if found.why != checks.NO_CAUSE or found.at is None:
            return found
        around = read_log_records(
            account.log_file, found.at - _CONTEXT, found.at + _CONTEXT, most=_CONTEXT_LINES, seconds=1.0
        )
        lines = [
            checks.log_text(checks.LogRow(at, level, scrub(message)), self._time_zone)
            for at, level, message in around.lines
        ]
        extra = [line for line in lines if line not in found.evidence]
        if around.cut:
            extra.append("More lines of the log around this time are left out.")
        return replace(found, evidence=(*found.evidence, *extra))


def _kept(found: checks.Finding, day: date) -> NewFinding:
    return NewFinding(
        key=checks.key_of(found, day),
        check=found.check.value,
        strategy=found.strategy,
        symbol=found.symbol,
        serious=found.serious,
        expected=scrub(found.expected),
        happened=scrub(found.happened),
        why=scrub(found.why),
        action=found.action,
        evidence=[scrub(line) for line in found.evidence],
    )


def _states(transitions: list[tuple[str, str, str | None, datetime]], until: datetime) -> dict[str, checks.StateFact]:
    """The state of each strategy at *until*. A pause of an orderly stop does not count."""
    found: dict[str, checks.StateFact] = {}
    for name, state, reason, at in transitions:
        if at >= until or reason == "graceful_shutdown":
            continue
        if state in ("discovered", "validated", "backtested", "promoted"):
            continue
        found[name] = checks.StateFact(state, reason, at)
    return found


def _moment(value: object) -> datetime:
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        msg = f"time without a time zone: {value}"
        raise ValueError(msg)
    return moment

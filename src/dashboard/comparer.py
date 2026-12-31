"""Compares each release that trades with its backtest, by itself (R50).

A thread of the dashboard looks every 10 minutes. For each release in the
portfolio of the paper and the live account that has traded, it queues one
replay (``research.py replay``) as soon as the stored daily bars reach a day
that was not compared yet. When the replay has finished, it compares and keeps
the result in ``dashboard.sqlite``. Nothing is downloaded here.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import yaml  # type: ignore[import-untyped]

from src.core import compare_rows
from src.core.errors import ConfigurationError
from src.core.live_compare import Comparison, TradeResult, compare
from src.core.releases import ReleaseError, ReleaseStore
from src.core.traded_past import read_traded_past
from src.dashboard.actions import ActionRefused
from src.dashboard.jobs import ENDED, REPLAY, JobStatus, command_of
from src.dashboard.log_lines import hide_account_numbers
from src.dashboard.price_data import READ_ERRORS, real_bars
from src.dashboard.settings import check_account
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from src.core.config import SystemConfig
    from src.core.releases import Release
    from src.dashboard.jobs import Job, JobQueue
    from src.dashboard.own_db import OwnDatabase
    from src.dashboard.settings import Account
    from src.dashboard.trading_process import TradingProcess


__all__: list[str] = ["COMPARED_MODES", "Comparer", "release_names"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

COMPARED_MODES = ("paper", "live")
"""A dry run is never compared, because its fills are invented (R34)."""
LOOK_SECONDS = 600.0
_COLLECT_SECONDS = 5.0
_PROBLEM_CHARS = 500
_NEW_YORK = ZoneInfo("America/New_York")
_UNREADABLE = (sqlite3.Error, OSError, ValueError, KeyError, ArithmeticError, ReleaseError, ConfigurationError)


@dataclass(frozen=True)
class _Pending:
    """A replay that was asked for, and whose result is still to be compared."""

    mode: str
    name: str
    release_id: str
    bars_day: date


def release_names(config: SystemConfig) -> list[str]:
    """The releases that the portfolio of an account names."""
    return list(config.execution.strategies)


def _newest_bar(config: SystemConfig, symbols: Sequence[str]) -> date | None:
    """The newest stored day of prices of any of *symbols* before today, as a replay counts it."""
    store = ParquetStore(Path(config.storage.historical_data_path).resolve())
    today = datetime.now(UTC).date()
    newest: date | None = None
    for symbol in symbols:
        stored = store.read(symbol, "STK", "1 day")
        if stored is None:
            continue
        days = [stamp.date() for stamp in real_bars(stored).index if stamp.date() < today]
        if days:
            newest = max(days[-1], newest or days[-1])
    return newest


class Comparer:
    """``look`` queues what is due and ``collect`` compares what has ended. ``start`` does both in a thread."""

    def __init__(
        self,
        trading: Mapping[str, TradingProcess],
        queue: JobQueue,
        database: OwnDatabase,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._trading = trading
        """By trading mode."""
        self._queue = queue
        self._database = database
        self._clock = clock
        self._lock = threading.RLock()
        self._pending: dict[int, _Pending] = {}
        self._tried: dict[tuple[str, str], date] = {}
        """The newest bar of the last replay of each release since this start, so that a failure is not repeated."""
        self._next_look = clock()
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None

    # ── The thread ───────────────────────────────────────────────────────

    def start(self) -> None:
        """Work until ``close``."""
        self._quit.clear()
        self._thread = threading.Thread(target=self._work, name="comparer", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """End the thread. A queued replay stays, and is compared after the next start."""
        self._quit.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def _work(self) -> None:
        while not self._quit.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception("The comparison with the backtest failed, and goes on", extra=_DOMAIN)
            self._quit.wait(_COLLECT_SECONDS)

    def tick(self) -> None:
        """Compare what has ended, and every 10 minutes look for new days."""
        self.collect()
        if self._clock() >= self._next_look:
            self._next_look = self._clock() + LOOK_SECONDS
            self.look()

    # ── Asking for replays ───────────────────────────────────────────────

    def look(self) -> None:
        """Queue a replay for each release with a new day. A fault of one does not stop the others."""
        for mode, process in self._trading.items():
            if mode not in COMPARED_MODES:
                continue
            view = process.look()
            if view.live is not None and view.live.busy_until is not None:
                continue  # around a morning run nothing else should work
            try:
                config = check_account(process.account.config_path)
            except ConfigurationError:
                logger.warning("The config of %s cannot be read, so nothing is compared", mode, exc_info=True)
                continue
            for name in release_names(config):
                try:
                    with self._lock:
                        self._consider(process.account, config, name)
                except (ActionRefused, *_UNREADABLE) as exc:
                    # Most often it has not traded yet.
                    logger.debug("%s of %s is not compared: %s", name, mode, exc, extra=_DOMAIN)

    def request(self, mode: str, name: str, action_id: int | None = None) -> str:
        """Queue a replay at once, as the button asks. Raises ``ActionRefused`` with the reason."""
        if mode not in COMPARED_MODES or mode not in self._trading:
            msg = "A dry run is never compared with a backtest, because its fills are invented."
            raise ActionRefused(msg)
        account = self._trading[mode].account
        try:
            config = check_account(account.config_path)
            with self._lock:
                number = self._consider(account, config, name, asked=True, action_id=action_id)
        except _UNREADABLE as exc:
            text = str(exc)
            raise ActionRefused(f"{text[:1].upper()}{text[1:]}.") from exc
        return f"The comparison is queued as run {number}. The result shows here when it has finished."

    def _consider(
        self,
        account: Account,
        config: SystemConfig,
        name: str,
        *,
        asked: bool = False,
        action_id: int | None = None,
    ) -> int | None:
        """Queue a replay of *name* if it is due, or if it was *asked* for. Returns the number of the job."""
        release = ReleaseStore.for_mode(account.releases_db, account.mode).get(name)
        past = read_traded_past(
            name, release.release_id, account.state_db, account.audit_db, base_currency=config.risk.base_currency
        )
        self._adopt()
        if any((found.mode, found.name) == (account.mode, name) for found in self._pending.values()):
            if asked:
                msg = "A comparison of this strategy is waiting or running already. See Runs."
                raise ActionRefused(msg)
            return None
        newest = _newest_bar(config, release.form.symbols)
        if newest is None or newest < past.start:
            if asked:
                msg = (
                    f"The stored daily prices do not reach {past.start:%d %B %Y} yet, the first day that it traded. "
                    "Atlas adds the prices of a day after its next morning run. The Data page can add them at once."
                )
                raise ActionRefused(msg)
            return None
        key = account.mode, release.release_id
        if not asked and not self._due(key, newest):
            return None
        number = self._queue.add(
            REPLAY.name,
            f"Compare {name} with its backtest ({account.label})",
            [f"--config={account.config_path}", "replay", name, "--only-newest", "--json"],
            action_id,
        )
        self._pending[number] = _Pending(account.mode, name, release.release_id, newest)
        self._tried[key] = newest
        return number

    def _due(self, key: tuple[str, str], newest: date) -> bool:
        tried = self._tried.get(key)
        if tried is not None and tried >= newest:
            return False
        stored = self._database.comparisons(*key)
        return not any(found.problem is None and found.bars_day >= newest.isoformat() for found in stored)

    # ── Comparing ────────────────────────────────────────────────────────

    def _adopt(self) -> None:
        """Follow replays that an earlier start of the dashboard queued."""
        for job in (*self._queue.active(), *self._queue.queued()):
            if job.kind == REPLAY.name and job.id not in self._pending:
                found = self._pending_of(job)
                if found is not None:
                    self._pending[job.id] = found

    def _pending_of(self, job: Job) -> _Pending | None:
        words = command_of(job.arguments)
        path = Path(job.arguments[0].removeprefix("--config="))
        for mode, process in self._trading.items():
            if process.account.config_path != path or len(words) < 2:  # noqa: PLR2004 - "replay" and the name
                continue
            try:
                release = ReleaseStore.for_mode(process.account.releases_db, process.account.mode).get(words[1])
                newest = _newest_bar(check_account(path), release.form.symbols)
            except (*_UNREADABLE, *READ_ERRORS):
                return None
            return None if newest is None else _Pending(mode, release.name, release.release_id, newest)
        return None

    def collect(self) -> None:
        """Compare each replay that has ended, or keep why it did not work."""
        with self._lock:
            self._adopt()
            for number, pending in list(self._pending.items()):
                job = self._queue.get(number)
                if job is not None and job.status not in ENDED:
                    continue
                del self._pending[number]
                if job is not None:
                    self._finish(job, pending)

    def _finish(self, job: Job, pending: _Pending) -> None:
        if job.status is not JobStatus.FINISHED or job.run_id is None:
            lines = (job.error or "").strip().splitlines()
            reason = lines[-1] if lines else "The replay was stopped before it finished."
            self._keep_problem(pending, f"The replay failed. {reason}")
            return
        try:
            self._compare(pending, job.run_id)
        except (*_UNREADABLE, *READ_ERRORS) as exc:
            logger.warning("Could not compare %s of %s", pending.name, pending.mode, exc_info=True, extra=_DOMAIN)
            self._keep_problem(pending, f"The two could not be compared: {exc}")

    def _keep_problem(self, pending: _Pending, problem: str) -> None:
        self._database.save_comparison_problem(
            account=pending.mode,
            strategy=pending.name,
            release_id=pending.release_id,
            bars_day=pending.bars_day.isoformat(),
            problem=hide_account_numbers(problem)[:_PROBLEM_CHARS],
        )

    def _compare(self, pending: _Pending, run_id: str) -> None:
        account = self._trading[pending.mode].account
        config = check_account(account.config_path)
        release = ReleaseStore.for_mode(account.releases_db, account.mode).get(pending.name)
        if release.release_id != pending.release_id:
            return  # another release took its place meanwhile, which gets a replay of its own
        past = read_traded_past(
            release.name,
            release.release_id,
            account.state_db,
            account.audit_db,
            base_currency=config.risk.base_currency,
        )
        replay = compare_rows.read_replay(account.releases_db, run_id, release.name)
        live = compare_rows.read_live(
            release.name,
            release.release_id,
            account.state_db,
            account.audit_db,
            zone_of=lambda symbol: config.execution.market_of(symbol).zone,
        )
        held = {
            position.symbol: position.sign * sum((lot.quantity for lot in position.lots), Decimal(0))
            for position in past.positions
        }
        found = compare(
            live,
            replay.records,
            first_day=past.start,
            last_day=replay.last_day,
            held=held,
            slippage=replay.slippage,
        )
        profit = compare_rows.read_profit(
            account.releases_db,
            run_id,
            account.audit_db,
            release.name,
            first_day=past.start,
            last_day=replay.last_day,
        )
        counts = _counts(found, release) | {
            "days": replay.days,
            "profit": profit,
            "limits_changed": self._limits_changed(account, past.start),
        }
        self._database.save_comparison(
            account=pending.mode,
            strategy=release.name,
            release_id=release.release_id,
            first_day=past.start.isoformat(),
            last_day=replay.last_day.isoformat(),
            bars_day=pending.bars_day.isoformat(),
            run_id=run_id,
            counts=counts,
            differences=[
                asdict(item)
                | {"day": item.day.isoformat(), "follows": None if item.follows is None else item.follows.isoformat()}
                for item in found.findings
            ],
        )

    def _limits_changed(self, account: Account, since: date) -> list[str]:
        """The days on which the dashboard changed the limits of risk. A change of a file by hand is not recorded."""
        if account.portfolio_file is None:
            return []
        days = set()
        for change in self._database.config_changes(account.portfolio_file, limit=1000):
            day = datetime.fromisoformat(change.at).astimezone(_NEW_YORK).date()
            if day < since:
                continue
            try:
                before, after = (yaml.safe_load(text) or {} for text in (change.before, change.after))
            except yaml.YAMLError:
                continue
            if before.get("risk") != after.get("risk"):
                days.add(day.isoformat())
        return sorted(days)


def _counts(found: Comparison, release: Release) -> dict[str, object]:
    """The numbers of a comparison. For a universe strategy a "trade" is a whole rebalance."""
    universe = release.form.kind == "universe"
    trades = found.rebalances if universe else found.trades

    def of(wanted: TradeResult) -> int:
        return sum(trade.result is wanted for trade in trades)

    return {
        "universe": universe,
        "compared": found.compared,
        "same": found.same,
        "differences": len(found.differences),
        "following": sum(item.follows is not None for item in found.findings),
        "explained": sum(item.explained and item.follows is None for item in found.findings),
        "trades": of(TradeResult.MATCHED),
        "trades_different": of(TradeResult.DIFFERENT),
        "trades_left_out": of(TradeResult.LEFT_OUT),
    }

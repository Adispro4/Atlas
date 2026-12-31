"""Writes the portfolio file of an account: which releases trade, with how much, and the limits (R30).

``src/core/portfolio.py`` reads it, for ``live.py`` as well. A change is checked
as ``live.py`` checks the whole config at its start, and refused if it would not
start with it. The file before and after each change is kept in ``dashboard.sqlite``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import yaml  # type: ignore[import-untyped]

from src.core.errors import ConfigurationError
from src.core.file_lock import FileLock, LockTimeoutError
from src.core.portfolio import Portfolio, PortfolioEntry, parse_portfolio, read_portfolio
from src.core.releases import ReleaseError, ReleaseStore, what_is_open
from src.dashboard.actions import ActionRefused
from src.dashboard.portfolio_change import compare
from src.dashboard.settings import check_account


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from pathlib import Path

    from src.dashboard.own_db import ConfigChange, OwnDatabase
    from src.dashboard.portfolio_change import PortfolioChange
    from src.dashboard.settings import Account


__all__: list[str] = ["PortfolioFile", "PortfolioView", "to_text"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_LOCK_SECONDS = 5.0
_REPLACE_TRIES = 20
_REPLACE_WAIT_SECONDS = 0.1
"""On Windows a file cannot be replaced while another program reads it."""

_HEADER = """\
# Portfolio of the {mode} account: what trades, with how much, and the limits.
# The dashboard writes this file and keeps every earlier version. It can also be edited by hand while
# Atlas is stopped, but the dashboard does not keep comments that are added here.
# A strategy whose weight or limits changed while it was not paused starts paused, with an alert.
# Nothing in here may also stand in the config file of the account.

# Names of releases, made with "research.py promote" from a backtest that was good enough, such as
#   trend_ko: {{weight: 0.10}}     # share of the equity that it works with, all together at most 1
# With "drift_action: automatic" beside the weight, Atlas halves new positions and then pauses the strategy if it
# falls further than its backtest makes likely. Without it, Atlas only asks. "pause_at_fall_pct: 12" pauses it at 12%.
# If a limit has room for only some of the orders of a morning, the strategies further up get it first.
"""
_RISK_HEADER = "\n# Amounts are in risk.base_currency of the config file\n"
_MUTED_HEADER = "\n# Alerts that are not sent, such as [connection_back]. All names: src/core/alerts.py\n"
_COMMENTS = {
    "initial_equity": "What Atlas trades with",
    "daily_loss_limit": "Nothing opens for the rest of the day after this loss",
    "kill_switch_max_drawdown_pct": "All positions are closed at this fall from the highest equity",
    "max_position_size": "Largest amount in one position",
    "per_strategy_max_notional": "Largest amount of one order",
    "per_strategy_max_contracts": "Most shares in one order",
    "concentration_limit_pct": "Most in one symbol, as % of the equity, all strategies together",
    "max_currency_exposure_pct": "Limit per foreign currency, as % of equity. null: shown, not limited",
    "entry_collar_pct": 'Worst entry price against the last close (%). A change needs "research.py recheck"',
}
_COMMENT_COLUMN = 40


@dataclass(frozen=True)
class PortfolioView:
    """What the file holds, and a stamp that says which version of it a page has shown."""

    portfolio: Portfolio
    stamp: str


class PortfolioFile:
    """The portfolio file of one account."""

    def __init__(self, account: Account, database: OwnDatabase) -> None:
        self._account = account
        self._database = database

    @property
    def path(self) -> Path | None:
        """``None`` if the account keeps its strategies in its config file, which the dashboard does not write."""
        return self._account.portfolio_file

    def read(self) -> PortfolioView:
        """The file as it is now. Raises ``ConfigurationError``."""
        path = self._known_path()
        return PortfolioView(read_portfolio(path), _stamp(path))

    def add(
        self,
        name: str,
        weight: float,
        stamp: str,
        who: str,
        *,
        drift_action: str = "alert",
        pause_at_fall_pct: float | None = None,
    ) -> str:
        """Put release *name* at the end of the list. It trades from the next start on.

        *drift_action* and *pause_at_fall_pct* say what follows if it falls further than its backtest makes likely.
        """
        entry = _entry(weight, drift_action, pause_at_fall_pct)

        def change(before: Portfolio) -> Portfolio:
            if name in before.strategies:
                msg = f"{name} is in the portfolio already."
                raise ActionRefused(msg)
            self._check_release(name)
            return before.model_copy(update={"strategies": {**before.strategies, name: entry}})

        rule, follows = _drift_words(entry)
        # As in the file, the record names only what is not the default.
        recorded = f", drift check: {rule}" if rule else ""
        self._write(change, stamp, who, f"{name} was added with a weight of {weight:.4g}{recorded}")
        return (
            f"{name} is in the portfolio with a weight of {weight:.2%}. It trades from the next start of Atlas. "
            f"{follows}"
        )

    def drop(self, name: str, stamp: str, who: str) -> str:
        """Take *name* out, which must hold nothing and have no order at IBKR."""

        def change(before: Portfolio) -> Portfolio:
            if name not in before.strategies:
                msg = f"{name} is not in the portfolio."
                raise ActionRefused(msg)
            self._check_holds_nothing(name)
            left = {other: entry for other, entry in before.strategies.items() if other != name}
            return before.model_copy(update={"strategies": left})

        self._write(change, stamp, who, f"{name} was taken out")
        return f"{name} is no longer in the portfolio."

    def save(
        self,
        after: Portfolio,
        stamp: str,
        who: str,
        *,
        not_paused: Callable[[Iterable[str]], Mapping[str, str]],
        larger_loss_confirmed: bool = False,
    ) -> str:
        """Save other weights, limits, drift settings, muted alerts or another order for the same strategies.

        *not_paused* gives those of some strategies that may trade now, with the
        reason. If a change concerns one of them, it is refused (R31). A larger
        loss limit needs *larger_loss_confirmed* (R32).
        """

        def change(before: Portfolio) -> Portfolio:
            what = compare(before, after)
            if what.added or what.removed:
                msg = "Strategies are added and taken out on the trading page of the account."
                raise ActionRefused(msg)
            if not what.anything:
                msg = "Nothing was changed."
                raise ActionRefused(msg)
            if what.larger_losses and not larger_loss_confirmed:
                msg = "This allows a larger loss than before. Confirm that as well."
                raise ActionRefused(msg)
            # Asked last, so that as little time as possible passes until the file is written.
            if trading := not_paused(what.affected):
                raise ActionRefused(" ".join(f"{name}: {_sentence(why)}" for name, why in trading.items()))
            return after

        self._write(change, stamp, who, lambda before: _change_words(compare(before, after)))
        return "The change is saved. It counts from the next start of Atlas."

    def last_change(self) -> ConfigChange | None:
        """The change that ``undo`` can take back: the newest one, if the file is still as it left it."""
        path = self._known_path()
        newest = next(iter(self._database.config_changes(path, limit=1)), None)
        if newest is None or newest.after != path.read_text(encoding="utf-8"):
            return None
        return newest

    def before_last_change(self) -> tuple[ConfigChange, Portfolio]:
        """The newest change and the version before it. Raises ``ActionRefused`` if it cannot be undone here."""
        try:
            last = self.last_change()
            if last is None:
                msg = "There is no change that can be undone, or the file was edited by hand since."
                raise ActionRefused(msg)
            before, after = (parse_portfolio(text, self._known_path()) for text in (last.before, last.after))
        except (ConfigurationError, OSError, sqlite3.Error) as exc:
            msg = f"The last change cannot be undone. {_sentence(str(exc))}"
            raise ActionRefused(msg) from exc
        if before.strategies.keys() != after.strategies.keys():
            msg = (
                "The last change added a strategy or took one out. Do the opposite on the trading page of the account."
            )
            raise ActionRefused(msg)
        return last, before

    # ── Checks ───────────────────────────────────────────────────────────

    def _check_release(self, name: str) -> None:
        """``live.py`` trades only releases of the level of its account, so nothing else is written."""
        if self._account.mode == "live":
            msg = "Promotion from paper to live trading is not built yet."
            raise ActionRefused(msg)
        store = ReleaseStore(self._account.releases_db)
        try:
            if name not in store.names():
                msg = f"There is no release {name} in use. Promote a tested strategy first."
                raise ActionRefused(msg)
            store.get(name)  # raises if it was changed in the database
        except ReleaseError as exc:
            raise ActionRefused(_sentence(str(exc))) from exc

    def _check_holds_nothing(self, name: str) -> None:
        if not self._account.state_db.exists():
            return  # Atlas has never traded here
        try:
            positions, orders = what_is_open(name, self._account.state_db, self._account.audit_db)
        except ReleaseError as exc:
            raise ActionRefused(_sentence(str(exc))) from exc
        if positions or orders:
            held = [f"{quantity:g} {symbol}" for symbol, quantity in positions.items()]
            held += ["an order at IBKR"] if orders else []
            msg = f"{name} still has {' and '.join(held)}. Close it first."
            raise ActionRefused(msg)

    # ── Writing ──────────────────────────────────────────────────────────

    def _known_path(self) -> Path:
        path = self._account.portfolio_file
        if path is None:
            msg = f"{self._account.config_path} names no portfolio file (storage.portfolio_file)"
            raise ConfigurationError(msg)
        return path

    def _write(
        self,
        change: Callable[[Portfolio], Portfolio],
        stamp: str,
        who: str,
        what: str | Callable[[Portfolio], str],
    ) -> None:
        """Replace the file as a whole. *stamp* is the version that the page showed, which must still be there."""
        try:
            path = self._known_path()
            with _locked(path):
                if _stamp(path) != stamp:
                    msg = "The portfolio file has changed since this page was loaded. Look at it again and repeat."
                    raise ActionRefused(msg)
                before = path.read_text(encoding="utf-8")
                now = read_portfolio(path)
                after = change(now)
                check_account(self._account.config_path, after)
                words = what if isinstance(what, str) else what(now)
                text = to_text(after, self._account.mode)
                with self._database.config_change(who=who, file=path, what=words, before=before, after=text):
                    _replace(path, text, after)
        except sqlite3.Error as exc:
            logger.exception("A change of the portfolio file could not be recorded", extra=_DOMAIN)
            msg = f"The portfolio file stays as it was, because the change could not be recorded. {_sentence(str(exc))}"
            raise ActionRefused(msg) from exc
        except (ConfigurationError, OSError) as exc:
            msg = f"The portfolio file stays as it was. {_sentence(str(exc))}"
            raise ActionRefused(msg) from exc


def to_text(portfolio: Portfolio, mode: str) -> str:
    """The whole file, with its explanations."""
    strategies = {name: entry.model_dump(exclude_defaults=True) for name, entry in portfolio.strategies.items()}
    lines = [_HEADER.format(mode=mode), _yaml({"strategies": strategies}), _RISK_HEADER, "risk:"]
    lines[-1] += "\n" if portfolio.risk else " {}\n"
    for name, value in portfolio.risk.items():
        setting = "  " + _yaml({name: value}).rstrip("\n")
        comment = _COMMENTS.get(name)
        lines.append(f"{setting:<{_COMMENT_COLUMN}}# {comment}\n" if comment else f"{setting}\n")
    if portfolio.muted_events is not None:
        lines += [_MUTED_HEADER, yaml.safe_dump({"muted_events": portfolio.muted_events}, default_flow_style=None)]
    return "".join(lines)


def _yaml(values: dict[str, Any]) -> str:
    return str(yaml.safe_dump(values, sort_keys=False, allow_unicode=True))


def _entry(weight: float, drift_action: str, pause_at_fall_pct: float | None) -> PortfolioEntry:
    if not 0 < weight <= 1:
        msg = "The weight must be more than 0% and at most 100%."
        raise ActionRefused(msg)
    action: Literal["alert", "automatic"]
    if drift_action == "alert":
        action = "alert"
    elif drift_action == "automatic":
        action = "automatic"
    else:
        msg = "Choose whether Atlas only tells you, or also acts by itself."
        raise ActionRefused(msg)
    if pause_at_fall_pct is not None:
        if not 0 < pause_at_fall_pct < 100:  # noqa: PLR2004 - percent
            msg = "The fall at which it pauses must be more than 0% and less than 100%."
            raise ActionRefused(msg)
        if action != "automatic":
            msg = (
                "A fall at which it pauses counts only if Atlas acts by itself. Choose that, or leave the field empty."
            )
            raise ActionRefused(msg)
    return PortfolioEntry(weight=weight, drift_action=action, pause_at_fall_pct=pause_at_fall_pct)


def _drift_words(entry: PortfolioEntry) -> tuple[str, str]:
    """What follows for *entry*, for the record of the change (empty for the default) and as a sentence."""
    if entry.drift_action == "alert":
        return "", "If it falls further than its backtest makes likely, Atlas only tells you."
    sentence = (
        "If it falls further than its backtest makes likely, Atlas acts by itself: new positions get half their "
        "size at the first limit, and it is paused at the second"
    )
    if entry.pause_at_fall_pct is None:
        return "acts by itself", f"{sentence}."
    fall = f"{entry.pause_at_fall_pct:g}%"
    return f"acts by itself, pauses at {fall}", f"{sentence}, or already at a fall of {fall}."


def _change_words(change: PortfolioChange) -> str:
    """The change for the record, with the old and new values."""
    words = []
    for name, (old, new) in change.entries.items():
        if old.weight != new.weight:
            words.append(f"{name}: weight {old.weight:.4g} to {new.weight:.4g}")
        rules = [_drift_words(entry)[0] or "only tells you" for entry in (old, new)]
        if rules[0] != rules[1]:
            words.append(f"{name}: drift check from '{rules[0]}' to '{rules[1]}'")
    words += [f"{limit}: {_value(old)} to {_value(new)}" for limit, (old, new) in change.limits.items()]
    if change.reordered:
        words.append("another order of the strategies")
    if change.muted:
        words.append("other alerts switched off")
    return ", ".join(words)


def _value(value: object) -> str:
    return "no limit" if value is None else f"{value}"


def _stamp(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        msg = f"cannot read the portfolio file {path}: {exc}"
        raise ConfigurationError(msg) from exc


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Keep other changes of the dashboard out, for example from a second browser tab."""
    try:
        with FileLock(path.with_name(f".{path.name}.lock"), timeout=_LOCK_SECONDS):
            yield
    except LockTimeoutError as exc:
        msg = "Another change is being saved. Try again in a moment."
        raise ActionRefused(msg) from exc


def _replace(path: Path, text: str, meant: Portfolio) -> None:
    """Swap the file in one step, once the new one is known to say what is meant."""
    new = path.with_name(f".{path.name}.new")
    try:
        with new.open("w", encoding="utf-8", newline="\n") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if read_portfolio(new) != meant:
            msg = "the new file would not say what was asked for"
            raise ConfigurationError(msg)
        for left in range(_REPLACE_TRIES, 0, -1):
            try:
                new.replace(path)
                return
            except PermissionError:
                if left == 1:
                    raise
                time.sleep(_REPLACE_WAIT_SECONDS)
    finally:
        new.unlink(missing_ok=True)


def _sentence(text: str) -> str:
    text = text[:1].upper() + text[1:]
    return text if text.endswith(".") else f"{text}."

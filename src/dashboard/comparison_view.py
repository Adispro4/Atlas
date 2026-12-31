"""What the pages say about a strategy and its backtest (R50, R93).

Everything comes from the newest comparison that ``Comparer`` kept in
``dashboard.sqlite``. Nothing is replayed or compared while a page is drawn.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.core.errors import ConfigurationError
from src.core.live_compare import Kind
from src.core.paper_evidence import backtest_of, compared, rules_of
from src.core.paper_step import PaperProgress, progress
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard.account_view import SOLVE_WORDS
from src.dashboard.backtest_shared import day_words
from src.dashboard.comparer import COMPARED_MODES, release_names
from src.dashboard.formatting import money, percent
from src.dashboard.live_start import live_start
from src.dashboard.settings import check_account
from src.dashboard.signal_words import cause_words, reason_words


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from src.core.releases import Release
    from src.dashboard.own_db import StoredComparison
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = ["ComparisonCard", "comparison_card", "open_differences"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_UNREADABLE = (sqlite3.Error, OSError, ValueError, KeyError, TypeError, ReleaseError, ConfigurationError)
_SHOWN = 5
"""Differences on the card, the newest first."""
_ADVICE: dict[str, str] = {
    Kind.SIGNAL: "Check the stored prices of this symbol, and whether a setting changed since the release.",
    Kind.REFUSAL: "Read the reason on the Signals and orders page, and check the limits of risk.",
    Kind.ORDER: "Check the capital and the position of that morning on the Signals and orders page.",
    Kind.FILL: "Look at the order on the Signals and orders page, and at the price of that day.",
    Kind.CLOSING: "Check how the stop loss and the target stood at IBKR on that day.",
}
_OUTSIDE = {"operator": "You closed it", "kill_switch": "The kill switch closed it", "outside": "Changed outside Atlas"}

_PRICES = (
    "The comparison reaches as far as the stored daily prices. Atlas adds those of a day after its next morning run."
)


@dataclass(frozen=True)
class Difference:
    day: str
    symbol: str
    title: str
    text: str
    note: str | None
    """What to look at, or for an explained one why it happened."""
    following: list[str] = field(default_factory=list)
    """Later ones that come from this one, in sentences."""


@dataclass(frozen=True)
class ComparisonCard:
    message: str | None = None
    """Why there is nothing to show."""
    problem: str | None = None
    """Why the last replay did not work. Figures of an earlier one may still be shown."""
    period: str | None = None
    facts: list[tuple[str, str]] = field(default_factory=list)
    paper: list[tuple[str, str]] = field(default_factory=list)
    paper_problem: str | None = None
    step_title: str = "Paper step"
    step_note: str | None = None
    """How the block of an open difference ends."""
    differences: list[Difference] = field(default_factory=list)
    more: int = 0
    explained: list[Difference] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    button: bool = False


def comparison_card(dashboard: Dashboard, account: Account, name: str) -> ComparisonCard:
    if account.mode not in COMPARED_MODES:
        return ComparisonCard(message="A dry run is never compared with a backtest, because its fills are invented.")
    try:
        release = ReleaseStore.for_mode(account.releases_db, account.mode).get(name)
    except (ReleaseError, sqlite3.Error, OSError) as exc:
        return ComparisonCard(message=f"There is no release that could be compared: {exc}")
    try:
        stored = dashboard.database.comparisons(account.mode, release.release_id)
    except (sqlite3.Error, ValueError) as exc:
        return ComparisonCard(message=f"The stored comparisons cannot be read: {exc}")
    good = _newest_good(stored)
    problem = stored[0].problem if stored else None
    dashboard_db = dashboard.settings.own_database
    step = _start_size if account.mode == "live" else _paper
    paper, paper_problem, open_count = step(account, release, dashboard_db)
    step_title = "Size at the start" if account.mode == "live" else "Paper step"
    step_note = SOLVE_WORDS if open_count else None
    if good is None:
        message = "Not compared yet. Atlas compares by itself once the stored daily prices reach a day it traded."
        return ComparisonCard(
            message=message,
            problem=problem,
            paper=paper,
            paper_problem=paper_problem,
            step_title=step_title,
            step_note=step_note,
            notes=[_PRICES],
            button=True,
        )
    currency = dashboard.setting("currency", "GBP")
    differences, more, explained = _differences(good.differences)
    return ComparisonCard(
        problem=problem,
        period=f"From {day_words(good.first_day)} to {day_words(good.last_day)}.",
        facts=_facts(good.counts, currency, open_count),
        paper=paper,
        paper_problem=paper_problem,
        step_title=step_title,
        step_note=step_note,
        differences=differences,
        more=more,
        explained=explained,
        notes=[_PRICES, *_notes(good.counts)],
        button=True,
    )


def _newest_good(stored: Sequence[StoredComparison]) -> StoredComparison | None:
    good = sorted(
        (found for found in stored if found.first_day is not None), key=lambda found: (found.last_day, found.at)
    )
    return good[-1] if good else None


def _facts(counts: Mapping[str, Any], currency: str, still_open: int | None) -> list[tuple[str, str]]:
    trades = "Rebalances" if counts["universe"] else "Complete trades"
    without = str(counts["differences"])
    if still_open is not None and (solved := counts["differences"] - still_open) > 0:
        without += f" ({solved} marked as solved)"
    facts = [
        ("Days compared", str(counts["days"])),
        ("The same", f"{counts['same']} of {counts['compared']} days of a symbol with something to compare"),
        ("Differences without a known reason", without),
        ("Later ones that follow from them", str(counts["following"])),
        ("Explained", str(counts["explained"])),
        (f"{trades} that match", str(counts["trades"])),
        (f"{trades} that differ", str(counts["trades_different"])),
    ]
    if counts["trades_left_out"]:
        facts.append(("Left out, held from before", str(counts["trades_left_out"])))
    profit = counts.get("profit", {}).get(currency)
    if profit is not None:
        facts.append(("Profit in trading", money(profit["live"], currency)))
        facts.append(("Profit in the backtest", money(profit["backtest"], currency)))
    return facts


def _notes(counts: Mapping[str, Any]) -> list[str]:
    days = counts.get("limits_changed") or []
    if not days:
        return []
    named = ", ".join(day_words(day) for day in days)
    return [
        f"The limits of risk were changed on {named}. The replay uses the limits of now for all days, "
        "so a difference before that day may come from this."
    ]


def _differences(found: Sequence[Mapping[str, Any]]) -> tuple[list[Difference], int, list[Difference]]:
    """The newest open ones with those that follow them, how many more there are, and the explained ones."""
    following: dict[tuple[str, str], list[str]] = {}
    for item in found:
        if item["follows"] is not None:
            following.setdefault((item["follows"], item["symbol"]), []).append(
                f"{day_words(item['day'])}: {item['title']}. {item['text']}"
            )
    roots = sorted((item for item in found if item["follows"] is None), key=lambda item: item["day"], reverse=True)
    open_ones = [item for item in roots if not item["explained"]]
    # Those that follow are shown under the first finding of their day and symbol only.
    shown = [
        Difference(
            day_words(item["day"]),
            item["symbol"],
            item["title"],
            item["text"],
            _ADVICE.get(item["kind"]),
            following.pop((item["day"], item["symbol"]), []),
        )
        for item in open_ones[:_SHOWN]
    ]
    explained = [
        Difference(day_words(item["day"]), item["symbol"], item["title"], item["text"], _cause(item))
        for item in roots
        if item["explained"]
    ][:_SHOWN]
    return shown, max(len(open_ones) - _SHOWN, 0), explained


def _cause(item: Mapping[str, Any]) -> str | None:
    cause = item.get("cause")
    if cause is None:
        return None
    if cause in _OUTSIDE:
        return f"{_OUTSIDE[cause]}."
    words = reason_words(cause) if item["kind"] != Kind.CLOSING else cause_words(cause)
    return f"Reason: {words}."


def _paper(
    account: Account, release: Release, dashboard_db: Path
) -> tuple[list[tuple[str, str]], str | None, int | None]:
    """The paper step (R93): its figures, why there are none, and the open differences (``None``: not known)."""
    try:
        config = check_account(account.config_path)
        rules = rules_of(config.promotion)
        needed, backtest_trades, first, last = backtest_of(account.releases_db, release, rules)
        matched = compared(dashboard_db, account.mode, release)
    except _UNREADABLE as exc:
        logger.warning("The paper step of %s cannot be worked out", release.name, exc_info=True, extra=_DOMAIN)
        return [], f"How many trades paper needs cannot be worked out: {exc}", None
    found = progress(
        rules,
        needed=needed,
        backtest_trades=backtest_trades,
        first_day=first,
        last_day=last,
        days=matched.days,
        trades=matched.trades,
        open_differences=matched.open_differences,
        today=datetime.now(UTC).date(),
    )
    what = "Matching rebalances" if release.form.kind == "universe" else "Matching trades"
    figures = [
        ("Trading days", f"{found.days} of {found.days_needed}"),
        (what, f"{found.trades} of {found.trades_needed}"),
        ("Open differences", str(found.open_differences)),
        ("Progress", _ready(found)),
    ]
    return figures, None, found.open_differences


def _start_size(
    account: Account, release: Release, dashboard_db: Path
) -> tuple[list[tuple[str, str]], str | None, int | None]:
    """Where a live release stands before its full weight (R81), like ``_paper``."""
    name = release.name
    try:
        config = check_account(account.config_path)
        matched = compared(dashboard_db, account.mode, release)
        state = live_start(account, config, release, dashboard_db)
    except _UNREADABLE as exc:
        logger.warning("The start size of %s cannot be worked out", name, exc_info=True, extra=_DOMAIN)
        return [], f"Where the start size stands cannot be worked out: {exc}", None
    confirmed = config.promotion.full_weight(name, release.release_id)
    if confirmed:
        words = "Confirmed. It trades its full weight."
    elif name not in config.capital.strategy_weights:
        words = "Not confirmed. It is not in the portfolio."
    else:
        words = f"Not confirmed. It trades {percent(state.traded)} of its {percent(state.weight)} weight."
        if state.missing is None and state.traded < state.weight:
            words += " You can confirm it on the trading page."
    what = "Matching live rebalances" if release.form.kind == "universe" else "Matching live trades"
    figures = [
        (what, f"{matched.trades} of {config.promotion.matching_trades(name)}"),
        ("Open differences", str(matched.open_differences)),
        ("Full weight", words),
    ]
    problem = None
    if matched.problem is not None:
        problem = f"The last comparison with the backtest is missing: {matched.problem}"
    return figures, problem, matched.open_differences


def _ready(found: PaperProgress) -> str:
    if found.complete:
        return "The numbers are reached and no difference is open"
    if found.likely is None:
        return "Not known, because its backtest made no trades"
    if found.days >= found.days_needed and found.trades >= found.trades_needed:
        return "The numbers are reached, but a difference is open"
    return f"The numbers are likely reached by {day_words(found.likely)}"


def open_differences(dashboard: Dashboard, account: Account) -> list[str]:
    """The strategies of an account that differ from their backtest, a sentence each, for the Overview.

    A difference whose incident was marked as solved is not counted.
    """
    if account.mode not in COMPARED_MODES:
        return []
    try:
        names = release_names(check_account(account.config_path))
    except ConfigurationError:
        return []  # the card says already what is wrong with the config
    lines: list[str] = []
    for name in names:
        try:
            release = ReleaseStore.for_mode(account.releases_db, account.mode).get(name)
            count = compared(dashboard.settings.own_database, account.mode, release).open_differences
        except _UNREADABLE as exc:
            logger.debug("No comparison of %s: %s", name, exc, extra=_DOMAIN)
            continue
        if count:
            lines.append(f"{name}: {count} difference{'' if count == 1 else 's'} from its backtest")
    return lines

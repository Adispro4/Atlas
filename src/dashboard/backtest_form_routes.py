"""The form of a new backtest: its checks, its start and the downloads that it offers (R10, R11).

The dashboard computes no signals and runs no backtest. The form is written as the
JSON request of ``research.py strategy-backtest``, which the queue of jobs runs.

A backtest from the form is one to develop the strategies (R70): it stops before
the days that are kept aside for the check on unseen data. The page says before
the start which day that is.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from starlette.responses import Response

from src.core.bar_checks import usable_bars
from src.core.config import TransactionCostConfig
from src.core.const import EXTRA_BARS, SYMBOL_PATTERN
from src.core.definitions import BUILT_FILES, DefinitionStore, StoredDefinition
from src.core.markets import MARKETS
from src.core.research_store import ResearchPeriods, first_unseen_day
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.backtest_shared import (
    backtest_store,
    cost_lines,
    day_words,
    known_run,
    prices_root,
    services,
)
from src.dashboard.jobs import DOWNLOAD_PRICES, DOWNLOAD_RATES, STRATEGY_BACKTEST
from src.dashboard.price_data import READ_ERRORS, PriceDataError, sessions
from src.dashboard.security import error_response
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import IBKR, list_providers, provider_root
from src.strategy.building import check_draft


if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from starlette.responses import HTMLResponse

    from src.core import backtest_results as data
    from src.core.config import ExecutionConfig
    from src.core.markets import Market
    from src.dashboard.navigation import Page
    from src.dashboard.rendering import Dashboard
    from src.strategy.definition import StrategyDraft


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

PAGES: tuple[Page, ...] = ()
"""The list of backtests, which leads to the form, is the page of the navigation."""

router = APIRouter()

_MAX_ROWS = 20
_MAX_LABEL = 200
_MAX_LISTED_SYMBOLS = 12
_MAX_DOWNLOAD_SYMBOLS = 500
_DEFAULT_YEARS = 5
_IMPLEMENTATIONS = Path("src/strategy/implementations")
"""As ``research.py`` sees it: relative to the folder that both are started in."""
_RATES_PAIR = "GBP.USD"
_FIRST_RATES = date(2010, 1, 1)


def _definitions(dashboard: Dashboard) -> DefinitionStore:
    return DefinitionStore(Path(dashboard.settings.research.storage.strategy_registry_db).resolve())


# ── The stored prices, for the form ──────────────────────────────────────


@dataclass(frozen=True)
class _Stored:
    """The days of the usable daily bars of one series, before today."""

    days: tuple[date, ...]
    problem: str | None = None


def _stored(root: Path, symbol: str, sec_type: str = "STK") -> _Stored:
    try:
        bars = ParquetStore(root).read(symbol, sec_type, "1 day")
        if bars is None:
            return _Stored(())
        today = datetime.now(UTC).date()
        return _Stored(tuple(stamp.date() for stamp in usable_bars(bars).index if stamp.date() < today))
    except READ_ERRORS as exc:
        return _Stored((), f"the stored prices cannot be read: {exc}")


# ── The form ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _RowValues:
    """One strategy of the form, as it was sent."""

    key: str
    name: str = ""
    shown: str = ""
    """The name that the list of versions was made for."""
    version: str = ""
    weight: str = ""
    keep: str = ""
    """Position of the strategy in the run that the form was filled from."""


@dataclass(frozen=True)
class _Wanted:
    """The symbols that a strategy trades or reads, and the daily bars it needs before it starts."""

    symbols: tuple[str, ...]
    traded: tuple[str, ...]
    """Those that it does not only read. Their market says on which days it runs."""
    needed: int | None = None
    ranked: bool = False


@dataclass
class _Row:
    """One strategy of the form, with what is known about it."""

    values: _RowValues
    versions: list[tuple[str, str]] = field(default_factory=list)
    version: str = ""
    entry: dict[str, Any] | None = None
    """What is written into the request, without its weight."""
    notes: list[str] = field(default_factory=list)
    lines: list[tuple[str, bool]] = field(default_factory=list)
    """What is stored for each symbol, and whether something is missing."""
    description: list[str] = field(default_factory=list)
    download: tuple[str, str] | None = None
    """Symbols and first day of a download that would help."""
    errors: list[str] = field(default_factory=list)
    wanted: _Wanted | None = None
    """The prices that it needs, if it can be said."""
    without_idea: bool = False
    """The version has no sentence on why it should make money (R87)."""


@dataclass
class _Form:
    source: data.Run | None
    start_text: str
    end_text: str
    equity_text: str
    label: str
    rows: list[_Row] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    rates: tuple[str, bool] = ("", False)
    rates_start: str = ""
    weights: str = ""
    request: dict[str, Any] | None = None
    provider: str = IBKR
    providers: list[str] = field(default_factory=lambda: [IBKR])
    """Those to choose from."""
    period: str = ""
    """What a run from this form tests, and which days it leaves out."""
    end_is_unseen: bool = False
    """The last day is among the days that are kept aside."""
    costs: list[tuple[str, str]] = field(default_factory=list)
    """Those of the markets of the chosen strategies."""

    @property
    def failed(self) -> bool:
        return bool(self.errors) or any(row.errors for row in self.rows)


class _Checker:
    """Reads what the form needs to know, once for each request."""

    def __init__(self, dashboard: Dashboard, source: data.Run | None) -> None:
        self.dashboard = dashboard
        self.source = source
        self.definitions = _definitions(dashboard)
        self.root = prices_root(dashboard)
        self.names = [item.name for item in self.definitions.newest()]
        self._stored: dict[tuple[str, str], _Stored] = {}
        self.source_rows = backtest_store(dashboard).strategies(source.run_id) if source else []

    def names_for(self, row: _Row) -> list[str]:
        kept = [row.values.name] if row.values.name and row.values.name not in self.names else []
        return [*kept, *self.names]

    def _source_entry(self, values: _RowValues) -> Mapping[str, Any] | None:
        if self.source is None or not (values.keep.isascii() and values.keep.isdigit()):
            return None
        position = int(values.keep)
        entries = self.source.entries
        if position >= len(entries) or entries[position].get("name") != values.name:
            return None
        return entries[position]

    def row(self, values: _RowValues) -> _Row:
        row = _Row(values)
        if not values.name:
            row.errors.append("Choose a strategy.")
            return row
        entry = self._source_entry(values)
        stored = {item.version: item for item in self.definitions.versions(values.name)}
        deleted = bool(stored) and self.definitions.get(values.name) is None
        used = None if entry is None else entry.get("version")
        same = used in stored and stored[used].definition == entry.get("parameters") if entry else False
        as_in_run = entry is not None and not same
        if as_in_run and self.source is not None:
            row.versions.append(("run", f"As in run {self.source.run_id}"))
        if not deleted:
            newest = max(stored, default=0)
            row.versions += [
                (str(number), f"Version {number}{' (newest)' if number == newest else ''}")
                for number in sorted(stored, reverse=True)
            ]
        elif same:
            row.versions.append((str(used), f"Version {used}"))
        offered = [value for value, _ in row.versions]
        if not offered:
            row.errors.append(
                f"There is no strategy {values.name}. It may have been deleted. Choose another one or remove this one."
            )
            return row
        default = offered[0] if entry is None else "run" if as_in_run else str(used)
        row.version = values.version if values.name == values.shown and values.version in offered else default

        if row.version == "run" and entry is not None:
            self._as_in_run(row, entry, stored, deleted)
        else:
            self._saved_version(row, stored[int(row.version)], entry, deleted)
        return row

    def _saved_version(
        self,
        row: _Row,
        stored: StoredDefinition,
        entry: Mapping[str, Any] | None,
        deleted: bool,
    ) -> None:
        row.entry = {"name": stored.name, "version": stored.version}
        row.without_idea = not deleted and not stored.idea.strip()
        newest = self.definitions.get(stored.name)
        if entry is not None:
            used = entry.get("version")
            if used == stored.version:
                row.entry["combinations_tried"] = entry.get("combinations_tried", 1)
                if deleted:
                    row.notes.append(f"The strategy was deleted since. Its version {used}, as saved, is used.")
                elif newest is not None and newest.version > stored.version:
                    row.notes.append(
                        f"This run used version {used}. The newest is now version {newest.version}. "
                        f"Version {used} is used unless you choose another one."
                    )
            elif used is not None:
                row.notes.append(f"This run used version {used}. You chose version {stored.version}.")
            else:
                row.notes.append(f"You chose version {stored.version}, not the numbers of the run.")
        draft, problems = check_draft(
            {"definition": dict(stored.definition), "symbol": stored.symbol, "schedule": stored.schedule}
        )
        if draft is None:
            row.errors.append(
                f"Version {stored.version} can no longer be read: {problems[0]['text']}. Save the strategy again."
            )
            return
        self._data(row, draft)

    def _as_in_run(
        self,
        row: _Row,
        entry: Mapping[str, Any],
        stored: Mapping[int, StoredDefinition],
        deleted: bool,
    ) -> None:
        name, file, used = row.values.name, entry.get("file"), entry.get("version")
        kept = {key: value for key, value in entry.items() if key != "weight"}
        kept["version"] = None
        row.entry = kept
        if file in BUILT_FILES:
            if used is None:
                row.notes.append(
                    "The numbers of this run are not a saved version, for example because a search made them. "
                    "They are sent again as they were."
                )
            elif used not in stored:
                row.notes.append(f"Version {used} is not saved any more. The form of the run is sent again as it was.")
            else:
                row.notes.append(
                    f"The saved version {used} is not the same any more. The form of the run is sent again as it was."
                )
            if deleted:
                row.notes.append("The strategy was deleted since.")
            elif stored:
                row.without_idea = not stored[max(stored)].idea.strip()
            draft, problems = check_draft(
                {
                    "definition": dict(entry.get("parameters") or {}),
                    "symbol": entry.get("symbol", ""),
                    "schedule": entry.get("schedule", "daily"),
                }
            )
            if draft is None:
                row.errors.append(f"The strategy of this run can no longer be read: {problems[0]['text']}.")
                return
            self._data(row, draft)
            return
        written = f"{file or name}.py"
        if not (_IMPLEMENTATIONS / written).is_file():
            row.errors.append(f"{name} was written as code, and its file {written} is not there any more.")
            return
        row.notes.append(f"Written as code. It runs with today's {written} and the numbers of that run.")
        saved = next((item for item in self.source_rows if item["strategy"] == name), None)
        traded = tuple(saved["symbols"]) if saved else tuple(filter(None, [str(entry.get("symbol") or "")]))
        row.wanted = _Wanted((*traded, *(saved["extra_symbols"] if saved else ())), traded)

    @staticmethod
    def _data(row: _Row, draft: StrategyDraft) -> None:
        row.description = draft.describe()
        definition = draft.definition
        if definition.kind == "ranked":
            row.wanted = _Wanted(definition.symbols, definition.symbols, definition.bars_needed, ranked=True)
        else:
            symbols = draft.symbol, *definition.other_symbols
            row.wanted = _Wanted(symbols, symbols[:1], definition.bars_needed)

    def stored(self, provider: str, symbol: str) -> _Stored:
        """The daily bars of *symbol* from *provider*, read once."""
        key = provider, symbol
        if key not in self._stored:
            self._stored[key] = _stored(provider_root(self.root, provider), symbol)
        return self._stored[key]

    def providers(self, rows: Sequence[_Row], chosen: str) -> tuple[list[str], str | None]:
        """IBKR, every other provider that has all symbols of all strategies, and the chosen one.

        The second value says what is wrong with the choice.
        """
        try:
            known = list_providers(self.root)
        except OSError as exc:
            logger.warning("Cannot list the providers: %s", exc, extra=_DOMAIN)
            known = [IBKR]
        symbols = list(dict.fromkeys(s for row in rows if row.wanted for s in row.wanted.symbols))
        offered = [IBKR] + [
            provider
            for provider in known
            if provider != IBKR and symbols and all(self.stored(provider, symbol).days for symbol in symbols)
        ]
        if chosen in offered:
            return offered, None
        if chosen in known:
            return [*offered, chosen], None
        return offered, f"There are no stored prices from {chosen}."

    def check_prices(self, row: _Row, provider: str, start: date | None, end: date | None) -> None:
        """What is stored of each symbol, and what a run would not get."""
        if row.wanted is None:
            return
        symbols, needed, ranked = row.wanted.symbols, row.wanted.needed, row.wanted.ranked
        imported = provider != IBKR
        wanted: list[str] = []
        fine = 0
        short_list = len(symbols) <= _MAX_LISTED_SYMBOLS
        for symbol in symbols:
            found = self.stored(provider, symbol)
            text, problems, error = _what_is_stored(found, needed, ranked, start, end, provider)
            if error:
                row.errors.append(f"{symbol}: {error}")
            if problems or error:
                wanted.append(symbol)
                # Without any prices the error says all there is to say.
                if found.days:
                    sentences = f" {'; '.join(problems).capitalize()}." if problems else ""
                    row.lines.append((f"{symbol}: {text}.{sentences}", bool(problems)))
            else:
                fine += 1
                if short_list:
                    row.lines.append((f"{symbol}: {text}.", False))
        if not short_list and fine:
            row.lines.append((f"{fine} of {len(symbols)} symbols have the daily prices that are needed.", False))
        if wanted and not imported:
            first = start or datetime.now(UTC).date() - timedelta(days=365 * _DEFAULT_YEARS)
            days_back = math.ceil(((needed or 0) + EXTRA_BARS) * 365 / 252) + 10
            row.download = ",".join(wanted[:_MAX_DOWNLOAD_SYMBOLS]), f"{first - timedelta(days=days_back):%Y%m%d}"


def _what_is_stored(
    found: _Stored, needed: int | None, ranked: bool, start: date | None, end: date | None, provider: str = IBKR
) -> tuple[str, list[str], str | None]:
    """In words what is stored of a symbol, what a run would miss, and why it cannot run at all.

    What stops the run is said in the last of the three only, so that no page says it twice.
    """
    days = found.days
    fetch = "Download" if provider == IBKR else "Import"
    source = "" if provider == IBKR else f" from {provider}"
    if not days:
        text = found.problem or f"no daily prices stored{source}"
        return text, [], f"{text}. {fetch} them first."
    problems: list[str] = []
    error = None
    if start is not None:
        before = sum(day < start for day in days)
        if days[-1] < start:
            error = f"the stored prices{source} end before the start. {fetch} more."
        elif needed is not None and len(days) <= needed:
            short = f"the strategy needs more than {needed} days of prices, and there are {len(days)}"
            if ranked:
                problems.append(short)
            else:
                error = f"{short}. {fetch} more."
        elif needed is not None and before < needed:
            problems.append(
                f"the strategy needs {needed} days before the start and there are {before}, so the run starts later"
            )
    # A few days without prices can be a weekend or a holiday.
    ends_early = end is not None and days[-1] < min(end, datetime.now(UTC).date() - timedelta(days=4))
    if ends_early and (start is None or days[-1] >= start):
        problems.append(f"they end before {day_words(end)}")
    return f"daily prices from {day_words(days[0])} to {day_words(days[-1])}", problems, error


def _date_field(text: str, name: str, errors: dict[str, str]) -> date | None:
    if not text:
        return None
    try:
        day = date.fromisoformat(text)
    except ValueError:
        errors[name] = "This is not a date."
        return None
    if day.year < 1970:  # noqa: PLR2004 - no market data before it
        errors[name] = "Choose a day from 1970 on."
        return None
    return day


def _weight(row: _Row) -> Decimal | None:
    """The weight in percent, or ``None`` with a message on the row."""
    try:
        value = Decimal(row.values.weight.strip().removesuffix("%").strip())
    except InvalidOperation:
        value = None
    if value is None or not value.is_finite() or not 0 < value <= 100:  # noqa: PLR2004
        row.errors.append("Enter a weight above 0 and up to 100 percent.")
        return None
    return value


def _check_fields(form: _Form) -> tuple[date | None, date | None, Decimal | None]:
    """The period and the starting money, with a message beside each field that is wrong."""
    today = datetime.now(UTC).date()
    start = _date_field(form.start_text, "start", form.errors)
    end = _date_field(form.end_text, "end", form.errors)
    if not form.start_text:
        form.errors["start"] = "Choose the first day."
    elif start is not None and start >= today:
        form.errors["start"] = "The first day must be before today."
    if start is not None and end is not None and end < start:
        form.errors["end"] = "The last day is before the first day."
    equity: Decimal | None = None
    if form.equity_text:
        try:
            equity = Decimal(form.equity_text.replace(",", ""))
        except InvalidOperation:
            equity = None
        if equity is None or not equity.is_finite() or not 0 < equity <= Decimal(10) ** 12:
            form.errors["equity"] = "Enter an amount above 0, or leave the field empty."
            equity = None
    if len(form.label) > _MAX_LABEL or any(c in form.label for c in "\0\r\n"):
        form.errors["label"] = f"A label is one line of at most {_MAX_LABEL} characters."
    return start, end, equity


def _first_unseen(
    share: float, first: date, newest: date, markets: Collection[Market]
) -> tuple[date | None, str | None]:
    """The day that the first test from *first* would keep the days from, or why there is none.

    The same as ``run_backtest()`` does it: the last *share* of the days from the
    start to the newest stored day on which one of *markets* was open.
    """
    try:
        days = sessions(first, newest, markets)
    except PriceDataError as exc:
        return None, str(exc)
    try:
        return first_unseen_day(days, share), None
    except ValueError:
        text = (
            f"There are {len(days)} trading days from the first day to the newest price. That is too few to keep "
            f"{share:.0%} of them aside. Choose an earlier first day."
        )
        return None, text


def _check_period(form: _Form, checker: _Checker, start: date, end: date | None) -> None:
    """Which days a run would test and which are kept aside (R70), with a message for a day among those."""
    names = [row.values.name for row in form.rows if row.values.name]
    if not names:
        return
    research = checker.dashboard.settings.research
    periods = ResearchPeriods(Path(research.storage.strategy_registry_db).resolve())
    try:
        fixed = [periods.unseen_from(name) for name in names]
    except (sqlite3.Error, ValueError) as exc:
        form.errors["strategies"] = f"The days that are kept aside cannot be read: {exc}"
        return
    complete = all(
        row.wanted and all(checker.stored(form.provider, symbol).days for symbol in row.wanted.symbols)
        for row in form.rows
    )
    symbols = [symbol for row in form.rows if row.wanted for symbol in row.wanted.traded]
    have = {day for symbol in symbols for day in checker.stored(form.provider, symbol).days} if complete else set()
    found = [day for day in fixed if day is not None]
    expected = None in fixed
    if expected:
        if not have or start > max(have):  # what is stored says by itself why it cannot run
            return
        names_of_markets = {research.execution.market_of(symbol).name for symbol in symbols}
        markets = [MARKETS[name] for name in names_of_markets]
        day, problem = _first_unseen(research.backtest.oos_split_ratio, start, max(have), markets)
        if day is None:
            form.errors["start"] = problem or ""
            return
        found.append(day)
    unseen = min(found)
    kept = f"The days from {day_words(unseen)} are kept aside for the check on unseen data."
    if start >= unseen:
        form.errors["start"] = f"{kept} Choose an earlier first day."
        return
    if end is not None and end >= unseen and "end" not in form.errors:
        form.errors["end"] = f"{kept} Choose an earlier last day, or leave it empty."
        form.end_is_unseen = True
    last_wanted = unseen - timedelta(days=1)
    if end is not None and start <= end < unseen:
        last_wanted = end
    tested = [day for day in have if start <= day <= last_wanted]
    words = [f"Tests {day_words(min(tested))} to {day_words(max(tested))}."] if tested else []
    words.append(kept)
    if expected:
        words.append("That day is fixed at the first test.")
    source = form.source
    if source is not None and not source.request.get("develop") and source.last_day is not None:
        went = date.fromisoformat(source.last_day[:10])
        if went >= unseen:
            words.append(
                f"The run that this is filled from went up to {day_words(went)}. "
                "The new run stops earlier than that one."
            )
    form.period = " ".join(words)


def _two_markets(execution: ExecutionConfig, row: _Row) -> str | None:
    """Why the backtest would refuse the symbols of the strategy, which live trading refuses too."""
    if row.wanted is None:
        return None
    cities = sorted({execution.market_of(symbol).city for symbol in row.wanted.traded})
    if len(cities) < 2:  # noqa: PLR2004
        return None
    return (
        f"{row.values.name} trades symbols from {' and '.join(cities)}, which open at different times. "
        "A backtest refuses such a strategy. Use symbols of one market only."
    )


def _costs(dashboard: Dashboard, rows: Sequence[_Row]) -> list[tuple[str, str]]:
    research = dashboard.settings.research
    listings = [research.execution.listing(symbol) for row in rows if row.wanted for symbol in row.wanted.traded]
    lines = cost_lines(
        [(listing.market, listing.currency) for listing in listings],
        research.backtest.transaction_costs.get("equities", TransactionCostConfig()).model_dump(),
        {currency: costs.model_dump() for currency, costs in research.backtest.london_costs.items()},
        research.backtest.default_slippage_bps,
        research.risk.entry_collar_pct,
    )
    if not listings:
        return [("Commission for each order", "Choose a strategy to see the commission for its market."), *lines]
    return lines


def _check_form(
    dashboard: Dashboard,
    source: data.Run | None,
    rows: Sequence[_RowValues],
    fields: Mapping[str, str],
) -> _Form:
    """Everything the form says, with a message beside each field that is wrong, and the request if nothing is."""
    form = _Form(
        source,
        fields.get("start", "").strip(),
        fields.get("end", "").strip(),
        fields.get("equity", "").strip(),
        fields.get("label", "").strip(),
        provider=fields.get("provider", "").strip() or IBKR,
    )
    start, end, equity = _check_fields(form)

    checker = _Checker(dashboard, source)
    total = Decimal(0)
    seen: set[str] = set()
    weights: list[Decimal | None] = []
    for values in rows[:_MAX_ROWS]:
        row = checker.row(values)
        weight = _weight(row)
        weights.append(weight)
        total += weight or 0
        if two := _two_markets(dashboard.settings.research.execution, row):
            row.errors.append(two)
        if values.name and values.name in seen:
            row.errors.append(f"{values.name} is in the list twice.")
        seen.add(values.name)
        form.rows.append(row)
    form.providers, problem = checker.providers(form.rows, form.provider)
    if problem:
        form.errors["provider"] = problem
    else:
        for row in form.rows:
            checker.check_prices(row, form.provider, start, end)
    if not form.rows:
        form.errors["strategies"] = "Add at least one strategy."
    elif len(rows) > _MAX_ROWS:
        form.errors["strategies"] = f"At most {_MAX_ROWS} strategies go into one run."
    if total > 100:  # noqa: PLR2004
        form.errors["strategies"] = f"The weights add up to {total:f}%. Together they can be at most 100%."
    elif any(row.values.name for row in form.rows) and all(weight is not None for weight in weights):
        form.weights = f"{total:f}% of the money is given to strategies. {Decimal(100) - total:f}% stays in cash."

    form.costs = _costs(dashboard, form.rows)
    _check_rates(form, prices_root(dashboard), start)
    if start is not None and "start" not in form.errors and "provider" not in form.errors:
        _check_period(form, checker, start, end)

    if not form.failed and start is not None:
        strategies = [
            {**row.entry, "weight": float(weight / 100)}
            for row, weight in zip(form.rows, weights, strict=True)
            if row.entry is not None and weight is not None
        ]
        form.request = {
            "strategies": strategies,
            "start": start.isoformat(),
            "end": None if end is None else end.isoformat(),
            "initial_equity": None if equity is None else float(equity),
            "label": form.label or None,
            "created_by": "operator",
            "batch": source.batch if source else None,
            "unseen_from": source.request.get("unseen_from") if source else None,
            "develop": True,
            "provider": form.provider,
        }
    return form


def _check_rates(form: _Form, root: Path, start: date | None) -> None:
    found = _stored(root, _RATES_PAIR, "CASH")
    first = start - timedelta(days=30) if start else _FIRST_RATES
    form.rates_start = f"{min(first, _FIRST_RATES):%Y%m%d}"
    if not found.days:
        text = found.problem or "Exchange rates between pounds and dollars are not stored"
        form.rates = f"{text}.", True
        form.errors["rates"] = "Download the exchange rates first."
    elif start is not None and found.days[0] > start:
        form.rates = f"Exchange rates are stored from {day_words(found.days[0])} only, after the start.", True
    else:
        form.rates = f"Exchange rates are stored from {day_words(found.days[0])} to {day_words(found.days[-1])}.", False


async def _posted(request: Request) -> tuple[list[_RowValues], dict[str, str]]:
    """The fields of the form. A row has a key, and its fields carry that key in their names."""
    sent = await request.form(max_fields=1000, max_files=0)
    fields = {name: value for name, value in sent.items() if isinstance(value, str)}
    keys = [key for key in sent.getlist("row") if isinstance(key, str) and key.isascii() and key.isalnum()]
    rows = [
        _RowValues(
            key,
            *(fields.get(f"{name}-{key}", "").strip() for name in ("name", "shown", "version", "weight", "keep")),
        )
        for key in dict.fromkeys(keys)
    ]
    return rows, fields


Posted = Annotated[tuple[list[_RowValues], dict[str, str]], Depends(_posted)]


def _source(dashboard: Dashboard, run_id: str) -> data.Run | None:
    return backtest_store(dashboard).run(run_id) if run_id else None


def _start_values(source: data.Run) -> tuple[list[_RowValues], dict[str, str]]:
    """The form as the run had it."""
    rows = []
    for position, entry in enumerate(source.entries[:_MAX_ROWS]):
        weight = Decimal(str(entry.get("weight", 1.0))) * 100
        rows.append(
            _RowValues(
                str(position),
                name=str(entry.get("name", "")),
                weight=f"{weight.normalize():f}",
                keep=str(position),
            )
        )
    equity = source.request.get("initial_equity")
    fields = {
        "start": str(source.request.get("start") or ""),
        "end": str(source.request.get("end") or ""),
        "equity": "" if equity is None else f"{Decimal(str(equity)).normalize():f}",
        "label": str(source.request.get("label") or ""),
        "provider": str(source.request.get("provider") or IBKR),
    }
    return rows, fields


@router.get("/backtests/new")
def new(request: Request, strategy: str = "", run: str = "") -> HTMLResponse:
    """The form, empty, with one strategy, or filled from a run."""
    dashboard, _ = services(request)
    source = None
    if run:
        source = known_run(dashboard, run)
        rows, fields = _start_values(source)
    else:
        rows, fields = [_RowValues("0", name=strategy, weight="100")], {}
    base = dashboard.settings.research.risk.base_currency
    other_currency = None
    if source is not None and fields["equity"]:
        # Runs saved before the base currency was a setting took this field in pounds.
        counted = (source.settings.get("risk") or {}).get("base_currency", "GBP")
        if counted != base:
            fields = fields | {"equity": ""}
            other_currency = counted
    form = _check_form(dashboard, source, rows, fields)
    # A run over the whole period is filled as it was, but its last day must not stop the new one.
    if source is not None and not source.request.get("develop") and form.end_is_unseen:
        form = _check_form(dashboard, source, rows, fields | {"end": ""})
    checker = _Checker(dashboard, source)
    for row in form.rows:
        if not row.values.name:
            row.errors.clear()
    return dashboard.page(
        "backtest_new.html",
        "/backtests",
        200,
        form=form,
        names={row.values.key: checker.names_for(row) for row in form.rows},
        all_names=checker.names,
        base_currency=base,
        other_currency=other_currency,
        config_equity=f"{base} {dashboard.settings.research.risk.initial_equity:,.0f}",
        today=(datetime.now(UTC).date() - timedelta(days=1)).isoformat(),
    )


@router.post("/parts/backtests/check")
def check(request: Request, posted: Posted) -> HTMLResponse:
    """What the form as it is now would get: the versions, the data, and what is wrong."""
    dashboard, _ = services(request)
    rows, fields = posted
    form = _check_form(dashboard, _source(dashboard, fields.get("source_run", "")), rows, fields)
    # What is still empty is only asked for when the run is started.
    if not form.start_text:
        form.errors.pop("start", None)
    for row in form.rows:
        if not row.values.name:
            row.errors.clear()
    return _answer(dashboard, form, started=False)


def _answer(dashboard: Dashboard, form: _Form, *, started: bool) -> HTMLResponse:
    """The pieces of the form that change. Each replaces the one with its id."""
    return dashboard.render("parts/backtest_check.html", form=form, started=started)


@router.post("/backtests/start")
def start(request: Request, posted: Posted) -> Response:
    """Queue ``research.py strategy-backtest`` for what the form says."""
    dashboard, queue = services(request)
    rows, fields = posted
    form = _check_form(dashboard, _source(dashboard, fields.get("source_run", "")), rows, fields)
    if form.request is None:
        return _answer(dashboard, form, started=True)
    text = json.dumps(form.request, indent=2, allow_nan=False)
    names = ", ".join(row.values.name for row in form.rows)
    number: list[int] = []

    def add(action_id: int) -> str:
        arguments = [
            f"--config={dashboard.settings.research_config_path}",
            "strategy-backtest",
            "--request",
            "{input}",
            "--json",
        ]
        title = f"Backtest {form.label or names}"[:200]
        number.append(queue.add(STRATEGY_BACKTEST.name, title, arguments, action_id, input_text=text))
        return f"Queued as run {number[0]}."

    outcome = dashboard.actions.run_numbered(
        request_info(request), "jobs.start", STRATEGY_BACKTEST.name, {"request": form.request}, add
    )
    if outcome.status != "done":
        return _refuse(dashboard, request, outcome.result, 400 if outcome.status == "refused" else 500)
    return Response(status_code=204, headers={"HX-Redirect": f"/runs/{number[0]}"})


def _refuse(dashboard: Dashboard, request: Request, message: str, status_code: int = 400) -> Response:
    return error_response(dashboard, request.headers, status_code, "Not done", message)


# ── Downloads ────────────────────────────────────────────────────────────


def _download_arguments(symbols: str, start: str) -> list[str]:
    """The arguments after ``download``. Raises ``ActionRefused`` for what the page must not send."""
    wanted = list(dict.fromkeys(symbols.split(",")))
    good = all(SYMBOL_PATTERN.fullmatch(name) and name[0].isalnum() for name in wanted)
    if not 0 < len(wanted) <= _MAX_DOWNLOAD_SYMBOLS or not good:
        msg = "These are not symbols."
        raise ActionRefused(msg)
    return [f"--symbols={','.join(wanted)}", _start_argument(start)]


def _start_argument(start: str) -> str:
    try:
        day = date.fromisoformat(start) if len(start) == 8 and start.isdigit() else None  # noqa: PLR2004
    except ValueError:
        day = None
    if day is None or day >= datetime.now(UTC).date():
        msg = "The first day of a download must be a date before today."
        raise ActionRefused(msg)
    return f"--start={start}"


_TWS = "This needs TWS or IB Gateway to be running."


@router.get("/backtests/confirm/download")
def confirm_download(request: Request, symbols: str = "", start: str = "") -> Response:
    """The sentence to agree to before a download is queued."""
    dashboard, _ = services(request)
    return confirm_prices_download(dashboard, request, symbols, start)


def confirm_prices_download(
    dashboard: Dashboard, request: Request, symbols: str, start: str, extra: Mapping[str, str] | None = None
) -> Response:
    """The dialog for a download of daily bars, or why it is not offered. *extra* is sent along with it."""
    try:
        arguments = _download_arguments(symbols, start)
    except ActionRefused as exc:
        return _refuse(dashboard, request, str(exc))
    return dashboard.render(
        "parts/confirm.html",
        title=DOWNLOAD_PRICES.title,
        sentence=f"{DOWNLOAD_PRICES.describe(arguments)} {_TWS}",
        url="/backtests/download",
        values={"symbols": symbols, "start": start, **(extra or {})},
        button="Queue the download",
    )


@router.get("/backtests/confirm/rates")
def confirm_rates(request: Request, start: str = "") -> Response:
    """The sentence to agree to before a download of exchange rates is queued."""
    dashboard, _ = services(request)
    return confirm_rates_download(dashboard, request, start)


def confirm_rates_download(
    dashboard: Dashboard, request: Request, start: str, extra: Mapping[str, str] | None = None
) -> Response:
    """The dialog for a download of exchange rates, or why it is not offered. *extra* is sent along with it."""
    try:
        arguments = [_start_argument(start)]
    except ActionRefused as exc:
        return _refuse(dashboard, request, str(exc))
    return dashboard.render(
        "parts/confirm.html",
        title=DOWNLOAD_RATES.title,
        sentence=f"{DOWNLOAD_RATES.describe(arguments)} {_TWS}",
        url="/backtests/rates",
        values={"start": start, **(extra or {})},
        button="Queue the download",
    )


def _queue_download(
    request: Request,
    kind: str,
    title: str,
    command: str,
    arguments: Callable[[], list[str]],
    confirmed: str,
    details: dict[str, object],
    page: str,
) -> Response:
    dashboard, queue = services(request)
    number: list[int] = []

    def add(action_id: int) -> str:
        if confirmed != "yes":
            msg = "This action needs to be confirmed."
            raise ActionRefused(msg)
        line = [f"--config={dashboard.settings.research_config_path}", command, *arguments()]
        number.append(queue.add(kind, title, line, action_id))
        return f"Queued as run {number[0]}."

    outcome = dashboard.actions.run_numbered(request_info(request), "jobs.start", kind, details, add)
    if outcome.status != "done":
        return _refuse(dashboard, request, outcome.result, 400 if outcome.status == "refused" else 500)
    return dashboard.render("parts/backtest_queued.html", number=number[0], page=page)


@router.post("/backtests/download")
def download(
    request: Request,
    symbols: Annotated[str, Form()],
    start: Annotated[str, Form()],
    confirmed: Annotated[str, Form()] = "",
    page: Annotated[str, Form()] = "",
) -> Response:
    """Queue ``research.py download``."""
    return _queue_download(
        request,
        DOWNLOAD_PRICES.name,
        DOWNLOAD_PRICES.title,
        "download",
        lambda: _download_arguments(symbols, start),
        confirmed,
        {"symbols": symbols, "start": start},
        page,
    )


@router.post("/backtests/rates")
def rates(
    request: Request,
    start: Annotated[str, Form()],
    confirmed: Annotated[str, Form()] = "",
    page: Annotated[str, Form()] = "",
) -> Response:
    """Queue ``research.py rates``."""
    return _queue_download(
        request,
        DOWNLOAD_RATES.name,
        DOWNLOAD_RATES.title,
        "rates",
        lambda: [_start_argument(start)],
        confirmed,
        {"start": start},
        page,
    )

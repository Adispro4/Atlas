"""The Backtests pages: ask for a backtest, and read its result (R10, R11, R67, R68).

The dashboard computes no signals and runs no backtest. The form is written as the
JSON request of ``research.py strategy-backtest``, which the queue of jobs runs,
and a result page reads the stored tables only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from src.core.bar_checks import usable_bars
from src.core.config import TransactionCostConfig
from src.core.const import EXTRA_BARS, SYMBOL_PATTERN
from src.core.definitions import DefinitionStore, StoredDefinition
from src.core.releases import open_read_only
from src.dashboard import backtest_data as data
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.formatting import MINUS, NONE, money, percent
from src.dashboard.jobs import DOWNLOAD_PRICES, DOWNLOAD_RATES, STRATEGY_BACKTEST, Job
from src.dashboard.navigation import Page, Section
from src.dashboard.price_data import READ_ERRORS, chart_time, real_bars
from src.dashboard.security import error_response
from src.dashboard.store import backtest_run_status
from src.data.historical.parquet_store import ParquetStore
from src.strategy.building import check_draft


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    import pandas as pd
    from starlette.responses import HTMLResponse

    from src.dashboard.jobs import JobQueue
    from src.dashboard.rendering import Dashboard
    from src.strategy.definition import StrategyDraft


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

PAGES: tuple[Page, ...] = (Page("Backtests", "/backtests", Section.RESEARCH),)

router = APIRouter()

_RUNS_PER_PAGE = 25
_TRADES_PER_PAGE = 25
_SIGNALS_PER_PAGE = 50
_DAYS_PER_PAGE = 50
_MAX_ROWS = 20
_MAX_LABEL = 200
_MAX_LISTED_SYMBOLS = 12
_MAX_DOWNLOAD_SYMBOLS = 500
_MAX_POINTS = 5000
_DEFAULT_YEARS = 5
_REFRESH_SECONDS = 2
_IMPLEMENTATIONS = Path("src/strategy/implementations")
"""As ``research.py`` sees it: relative to the folder that both are started in."""
_BUILT_FILES = frozenset({"built_single", "built_ranked"})
_RATES_PAIR = "GBP.USD"
_FIRST_RATES = date(2010, 1, 1)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_STATUS_WORDS = {
    "running": "Running",
    "finished": "Finished",
    "failed": "Failed",
    "stopped": "Stopped",
    "unknown, started outside the dashboard": "Unknown, started outside the dashboard",
}
_OUTCOME_WORDS = {
    "missed": "Not run",
    "no_signal": "No signal",
    "no_delta": "No change needed",
    "skipped": "Skipped",
    "waiting": "Waiting for sales to fill",
    "submitted": "Order sent",
    "rejected": "Refused",
}
_REASON_WORDS = {
    "stop_loss": "Stop-loss",
    "take_profit": "Target",
    "target_weight": "Rebalance",
    "reversal": "Turned around",
    "signal": "Signal",
}
_READ_PROBLEMS = (sqlite3.Error, ValueError, KeyError, TypeError, OSError)


# ── Words ────────────────────────────────────────────────────────────────


def _day(value: date | str | None) -> str:
    if value is None:
        return NONE
    day = date.fromisoformat(value[:10]) if isinstance(value, str) else value
    return f"{day.day} {day:%b %Y}"


def _decimal(value: object, places: int = 2) -> str:
    found = data.number(value)
    if found is None:
        return NONE
    text = f"{abs(found):,.{places}f}"
    return f"{MINUS}{text}" if found < 0 and float(text.replace(",", "")) else text


def _count(value: object) -> str:
    found = data.number(value)
    return NONE if found is None else f"{found:,.4f}".rstrip("0").rstrip(".")


def _share(value: object) -> str:
    return percent(data.number(value))


def _signed(value: float | None) -> str:
    """A percentage that says with its sign whether it is a gain or a loss."""
    if value is None:
        return NONE
    text = percent(value)
    return f"+{text}" if value > 0 and text != "0.00%" else text


def _money(value: object, currency: str) -> str:
    return money(data.number(value), currency)


def _reason(value: object) -> str:
    text = str(value or "")
    return _REASON_WORDS.get(text, text[:1].upper() + text[1:]) if text else NONE


def _page_number(text: str) -> int:
    return int(text) if text.isascii() and text.isdigit() and 0 < int(text) < 10**6 else 1


def _pages_of(total: int, per_page: int) -> int:
    return max(math.ceil(total / per_page), 1)


# ── What the routes use ──────────────────────────────────────────────────


def _services(request: Request) -> tuple[Dashboard, JobQueue]:
    return request.app.state.dashboard, request.app.state.jobs


def _currency(dashboard: Dashboard) -> str:
    return dashboard.database.get_setting("currency") or "GBP"


def _store(dashboard: Dashboard) -> data.BacktestStore:
    return data.BacktestStore(Path(dashboard.settings.research.storage.strategy_registry_db).resolve())


def _definitions(dashboard: Dashboard) -> DefinitionStore:
    return DefinitionStore(Path(dashboard.settings.research.storage.strategy_registry_db).resolve())


def _prices_root(dashboard: Dashboard) -> Path:
    """The folder whose bars the backtest reads."""
    return Path(dashboard.settings.research.storage.historical_data_path).resolve()


def _status(queue: JobQueue, run: data.Run) -> str:
    return backtest_run_status(run.status, queue.status_of_run(run.run_id) if run.status == "running" else None)


def _job_of_run(queue: JobQueue, run_id: str) -> Job | None:
    """The newest job that made the run."""
    found = [job for job in (*queue.active(), *queue.queued()) if job.run_id == run_id]
    if not found:
        ended, _ = queue.ended(status=None, kind=STRATEGY_BACKTEST.name, page=1, per_page=1000)
        found = [job for job in ended if job.run_id == run_id]
    return max(found, key=lambda job: job.id) if found else None


def _known(dashboard: Dashboard, run_id: str) -> data.Run:
    run = _store(dashboard).run(run_id)
    if run is None:
        raise HTTPException(status_code=404)
    return run


# ── The list ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _ListRow:
    run: data.Run
    status: str
    words: str
    period: str
    figures: tuple[str, str, str, str, str]
    """Return, yearly return, Sharpe, largest drawdown, trades."""


def _period(run: data.Run) -> str:
    if run.first_day and run.last_day:
        return f"{_day(run.first_day)} to {_day(run.last_day)}"
    start, end = run.request.get("start"), run.request.get("end")
    if not start:
        return NONE
    return f"{_day(str(start))} to {_day(str(end)) if end else 'the newest day'}"


def _list_row(run: data.Run, status: str, currency: str) -> _ListRow:
    view = run.metrics.get(currency) if status == "finished" else None
    figures = (NONE,) * 5
    if isinstance(view, dict):
        figures = (
            _share(view.get("total_return")),
            _share(view.get("cagr")),
            _decimal(view.get("sharpe")),
            _share(view.get("max_drawdown")),
            _count(view.get("num_trades")),
        )
    return _ListRow(run, status, _STATUS_WORDS.get(status, status), _period(run), figures)  # type: ignore[arg-type]


@router.get("/backtests")
def backtests(
    request: Request, strategy: str = "", by: str = "", batch: str = "", status: str = "", page: str = "1"
) -> HTMLResponse:
    """The backtests, newest first."""
    dashboard, queue = _services(request)
    currency = _currency(dashboard)
    problem = None
    try:
        runs = _store(dashboard).runs()
    except _READ_PROBLEMS as exc:
        logger.warning("Saved backtests cannot be read: %s", exc, extra=_DOMAIN)
        runs, problem = [], f"The saved backtests cannot be read: {exc}"
    found = [(run, _status(queue, run)) for run in runs]
    filters = {"strategy": strategy, "by": by, "batch": batch, "status": status}
    shown = [
        (run, state)
        for run, state in found
        if (not strategy or strategy in run.names)
        and (not by or run.created_by == by)
        and (not batch or run.batch == batch)
        and (not status or state == status)
    ]
    pages = _pages_of(len(shown), _RUNS_PER_PAGE)
    number = min(_page_number(page), pages)
    query = {name: value for name, value in filters.items() if value}

    def link(target: int) -> str:
        return "/backtests?" + urlencode({**query, "page": target})

    return dashboard.page(
        "backtests.html",
        "/backtests",
        200,
        rows=[
            _list_row(run, state, currency)
            for run, state in shown[(number - 1) * _RUNS_PER_PAGE : number * _RUNS_PER_PAGE]
        ],
        problem=problem,
        total=len(shown),
        any_runs=bool(found),
        number=number,
        pages=pages,
        previous=link(number - 1) if number > 1 else None,
        following=link(number + 1) if number < pages else None,
        filters=filters,
        strategies=sorted({name for run, _ in found for name in run.names}),
        creators=sorted({run.created_by for run, _ in found}),
        batches=sorted({run.batch for run, _ in found if run.batch}),
        run_statuses=sorted({(state, _STATUS_WORDS.get(state, state)) for _, state in found}),
        money_in=currency,
    )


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

    @property
    def failed(self) -> bool:
        return bool(self.errors) or any(row.errors for row in self.rows)


class _Checker:
    """Reads what the form needs to know, once for each request."""

    def __init__(self, dashboard: Dashboard, source: data.Run | None) -> None:
        self.dashboard = dashboard
        self.source = source
        self.definitions = _definitions(dashboard)
        self.root = _prices_root(dashboard)
        self.names = [item.name for item in self.definitions.newest()]
        self.source_rows = _store(dashboard).strategies(source.run_id) if source else []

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

    def row(self, values: _RowValues, start: date | None, end: date | None) -> _Row:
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
            self._as_in_run(row, entry, stored, deleted, start, end)
        else:
            self._saved_version(row, stored[int(row.version)], entry, deleted, start, end)
        return row

    def _saved_version(
        self,
        row: _Row,
        stored: StoredDefinition,
        entry: Mapping[str, Any] | None,
        deleted: bool,
        start: date | None,
        end: date | None,
    ) -> None:
        row.entry = {"name": stored.name, "version": stored.version}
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
        self._data(row, draft, start, end)

    def _as_in_run(
        self,
        row: _Row,
        entry: Mapping[str, Any],
        stored: Mapping[int, StoredDefinition],
        deleted: bool,
        start: date | None,
        end: date | None,
    ) -> None:
        name, file, used = row.values.name, entry.get("file"), entry.get("version")
        kept = {key: value for key, value in entry.items() if key != "weight"}
        kept["version"] = None
        row.entry = kept
        if file in _BUILT_FILES:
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
            self._data(row, draft, start, end)
            return
        written = f"{file or name}.py"
        if not (_IMPLEMENTATIONS / written).is_file():
            row.errors.append(f"{name} was written as code, and its file {written} is not there any more.")
            return
        row.notes.append(f"Written as code. It runs with today's {written} and the numbers of that run.")
        saved = next((item for item in self.source_rows if item["strategy"] == name), None)
        symbols = [*saved["symbols"], *saved["extra_symbols"]] if saved else [str(entry.get("symbol") or "")]
        self._symbols(row, [symbol for symbol in symbols if symbol], None, False, start, end)

    def _data(self, row: _Row, draft: StrategyDraft, start: date | None, end: date | None) -> None:
        row.description = draft.describe()
        definition = draft.definition
        if definition.kind == "ranked":
            symbols, ranked = list(definition.symbols), True
        else:
            symbols, ranked = [draft.symbol, *definition.other_symbols], False
        self._symbols(row, symbols, definition.bars_needed, ranked, start, end)

    def _symbols(
        self, row: _Row, symbols: Sequence[str], needed: int | None, ranked: bool, start: date | None, end: date | None
    ) -> None:
        """What is stored of each symbol, and what a run would not get."""
        wanted: list[str] = []
        fine = 0
        short_list = len(symbols) <= _MAX_LISTED_SYMBOLS
        for symbol in symbols:
            found = _stored(self.root, symbol)
            text, problems, error = _what_is_stored(found, needed, ranked, start, end)
            if error:
                row.errors.append(f"{symbol}: {error}")
            if problems or error:
                wanted.append(symbol)
                sentences = f" {'; '.join(problems).capitalize()}." if problems else ""
                row.lines.append((f"{symbol}: {text}.{sentences}", True))
            else:
                fine += 1
                if short_list:
                    row.lines.append((f"{symbol}: {text}.", False))
        if not short_list and fine:
            row.lines.append((f"{fine} of {len(symbols)} symbols have the daily prices that are needed.", False))
        if wanted:
            first = start or datetime.now(UTC).date() - timedelta(days=365 * _DEFAULT_YEARS)
            days_back = math.ceil(((needed or 0) + EXTRA_BARS) * 365 / 252) + 10
            row.download = ",".join(wanted[:_MAX_DOWNLOAD_SYMBOLS]), f"{first - timedelta(days=days_back):%Y%m%d}"


def _what_is_stored(
    found: _Stored, needed: int | None, ranked: bool, start: date | None, end: date | None
) -> tuple[str, list[str], str | None]:
    """In words what is stored of a symbol, what a run would miss, and why it cannot run at all."""
    days = found.days
    if not days:
        text = found.problem or "no daily prices stored"
        return text, [], f"{text}. Download them first."
    problems: list[str] = []
    error = None
    if start is not None:
        before = sum(day < start for day in days)
        if days[-1] < start:
            problems.append("they end before the start")
            error = "the stored prices end before the start."
        elif needed is not None and len(days) <= needed:
            problems.append(f"the strategy needs more than {needed} days, and there are {len(days)}")
            if not ranked:
                error = "too few days of prices for this strategy. Download more."
        elif needed is not None and before < needed:
            problems.append(
                f"the strategy needs {needed} days before the start and there are {before}, so the run starts later"
            )
    # A few days without prices can be a weekend or a holiday.
    if end is not None and days[-1] < min(end, datetime.now(UTC).date() - timedelta(days=4)):
        problems.append(f"they end before {_day(end)}")
    return f"daily prices from {_day(days[0])} to {_day(days[-1])}", problems, error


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
    )
    start, end, equity = _check_fields(form)

    checker = _Checker(dashboard, source)
    total = Decimal(0)
    seen: set[str] = set()
    weights: list[Decimal | None] = []
    for values in rows[:_MAX_ROWS]:
        row = checker.row(values, start, end)
        weight = _weight(row)
        weights.append(weight)
        total += weight or 0
        if values.name and values.name in seen:
            row.errors.append(f"{values.name} is in the list twice.")
        seen.add(values.name)
        form.rows.append(row)
    if not form.rows:
        form.errors["strategies"] = "Add at least one strategy."
    elif len(rows) > _MAX_ROWS:
        form.errors["strategies"] = f"At most {_MAX_ROWS} strategies go into one run."
    if total > 100:  # noqa: PLR2004
        form.errors["strategies"] = f"The weights add up to {total:f}%. Together they can be at most 100%."
    elif all(weight is not None for weight in weights) and weights:
        form.weights = f"{total:f}% of the money is given to strategies. {Decimal(100) - total:f}% stays in cash."

    _check_rates(form, _prices_root(dashboard), start)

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
        form.rates = f"Exchange rates are stored from {_day(found.days[0])} only, after the start.", True
    else:
        form.rates = f"Exchange rates are stored from {_day(found.days[0])} to {_day(found.days[-1])}.", False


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
    return _store(dashboard).run(run_id) if run_id else None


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
    }
    return rows, fields


def _assumptions(dashboard: Dashboard) -> list[tuple[str, str]]:
    research = dashboard.settings.research
    costs = research.backtest.transaction_costs.get("equities", TransactionCostConfig())
    return _cost_lines(costs.model_dump(), research.backtest.default_slippage_bps, research.risk.entry_collar_pct)


def _cost_lines(costs: Mapping[str, Any], slippage_bps: object, collar_pct: object) -> list[tuple[str, str]]:
    rate = data.number(costs.get("rate")) or 0.0
    if costs.get("model") == "basis_points":
        commission = f"{rate / 100:g}% of the value of an order"
    else:
        commission = f"{rate:g} per share"
    commission += f", at least {data.number(costs.get('minimum')) or 0:g}"
    if maximum := data.number(costs.get("maximum_pct")):
        commission += f", at most {maximum:g}% of the value"
    slippage = data.number(slippage_bps) or 0.0
    collar = data.number(collar_pct) or 0.0
    return [
        ("Commission for each order, in the currency of the price", commission),
        ("Slippage", f"{slippage / 100:g}% of the price, against you"),
        ("Entry limit", f"an entry at the open pays at most {collar:g}% worse than the last close"),
    ]


@router.get("/backtests/new")
def new(request: Request, strategy: str = "", run: str = "") -> HTMLResponse:
    """The form, empty, with one strategy, or filled from a run."""
    dashboard, _ = _services(request)
    source = None
    if run:
        source = _known(dashboard, run)
        rows, fields = _start_values(source)
    else:
        rows, fields = [_RowValues("0", name=strategy, weight="100")], {}
    form = _check_form(dashboard, source, rows, fields)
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
        assumptions=_assumptions(dashboard),
        config_equity=f"USD {dashboard.settings.research.risk.initial_equity_usd:,.0f}",
        today=(datetime.now(UTC).date() - timedelta(days=1)).isoformat(),
    )


@router.post("/parts/backtests/check")
def check(request: Request, posted: Posted) -> HTMLResponse:
    """What the form as it is now would get: the versions, the data, and what is wrong."""
    dashboard, _ = _services(request)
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
    dashboard, queue = _services(request)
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
    if not 0 < len(wanted) <= _MAX_DOWNLOAD_SYMBOLS or not all(SYMBOL_PATTERN.fullmatch(name) for name in wanted):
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
    dashboard, _ = _services(request)
    try:
        arguments = _download_arguments(symbols, start)
    except ActionRefused as exc:
        return _refuse(dashboard, request, str(exc))
    return dashboard.render(
        "parts/confirm.html",
        title=DOWNLOAD_PRICES.title,
        sentence=f"{DOWNLOAD_PRICES.describe(arguments)} {_TWS}",
        url="/backtests/download",
        values={"symbols": symbols, "start": start},
        button="Queue the download",
    )


@router.get("/backtests/confirm/rates")
def confirm_rates(request: Request, start: str = "") -> Response:
    """The sentence to agree to before a download of exchange rates is queued."""
    dashboard, _ = _services(request)
    try:
        arguments = [_start_argument(start)]
    except ActionRefused as exc:
        return _refuse(dashboard, request, str(exc))
    return dashboard.render(
        "parts/confirm.html",
        title=DOWNLOAD_RATES.title,
        sentence=f"{DOWNLOAD_RATES.describe(arguments)} {_TWS}",
        url="/backtests/rates",
        values={"start": start},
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
) -> Response:
    dashboard, queue = _services(request)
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
    return dashboard.render("parts/backtest_queued.html", number=number[0])


@router.post("/backtests/download")
def download(
    request: Request,
    symbols: Annotated[str, Form()],
    start: Annotated[str, Form()],
    confirmed: Annotated[str, Form()] = "",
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
    )


@router.post("/backtests/rates")
def rates(request: Request, start: Annotated[str, Form()], confirmed: Annotated[str, Form()] = "") -> Response:
    """Queue ``research.py rates``."""
    return _queue_download(
        request,
        DOWNLOAD_RATES.name,
        DOWNLOAD_RATES.title,
        "rates",
        lambda: [_start_argument(start)],
        confirmed,
        {"start": start},
    )


# ── One result ───────────────────────────────────────────────────────────


def _price_currencies(root: Path, symbols: Sequence[str]) -> dict[str, str]:
    """The currency of the prices of each symbol, by the rule of the backtest: USD if nothing else is recorded."""
    found = dict.fromkeys(symbols, "USD")
    database = root / "metadata.sqlite"
    if not database.exists():
        return found
    try:
        with closing(open_read_only(database)) as connection:
            rows = connection.execute(
                "SELECT symbol, currency FROM download_state WHERE sec_type = 'STK' AND bar_size = '1 day'"
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Currencies of the prices cannot be read: %s", exc, extra=_DOMAIN)
        return found
    found.update({str(symbol): str(currency) for symbol, currency in rows if symbol in found and currency})
    return found


def _bars(root: Path, symbol: str) -> pd.DataFrame | None:
    """The stored daily bars that the backtest reads, without placeholders."""
    try:
        bars = ParquetStore(root).read(symbol, "STK", "1 day")
        return None if bars is None else real_bars(bars)
    except READ_ERRORS as exc:
        logger.warning("Prices of %s cannot be read: %s", symbol, exc, extra=_DOMAIN)
        return None


def _bar_cache(root: Path) -> Callable[[str], pd.DataFrame | None]:
    """Reads the bars of each symbol once."""
    found: dict[str, pd.DataFrame | None] = {}

    def read(symbol: str) -> pd.DataFrame | None:
        if symbol not in found:
            found[symbol] = _bars(root, symbol)
        return found[symbol]

    return read


def _excursion_of(trade: Mapping[str, Any], read: Callable[[str], pd.DataFrame | None]) -> data.Excursion | None:
    bars = read(str(trade["symbol"]))
    return None if bars is None else data.excursion(trade, bars)


def _average_exposure(rows: Sequence[Mapping[str, Any]]) -> float | None:
    shares = []
    for row in rows:
        exposure, equity = data.number(row["exposure"]), data.number(row["equity"])
        if exposure is not None and equity is not None and equity > 0:
            shares.append(exposure / equity)
    return sum(shares) / len(shares) if shares else None


def _figures(
    view: Mapping[str, Any], equity: Sequence[Mapping[str, Any]], trades: Sequence[Mapping[str, Any]], currency: str
) -> list[tuple[str, str, str | None]]:
    start = data.number(view.get("start_equity"))
    days = [str(row["day"]) for row in equity]
    values = [float(row["equity"]) for row in equity]
    longest = data.longest_drawdown(days, start, values) if start is not None else None
    if longest is None:
        length, span = (NONE, None) if start is None else ("0 trading days", None)
    else:
        length = f"{longest[0]:,} trading day{'' if longest[0] == 1 else 's'}"
        span = f"{_day(longest[1])} to {_day(longest[2])}"
    results = [result for trade in trades if (result := data.trade_result(trade, currency)) is not None]
    average = sum(results) / len(results) if results else None
    return [
        ("Final equity", _money(view.get("end_equity"), currency), f"started with {_money(start, currency)}"),
        ("Return", _share(view.get("total_return")), None),
        ("Yearly return", _share(view.get("cagr")), None),
        ("Sharpe", _decimal(view.get("sharpe")), "return for each unit of risk"),
        ("Sortino", _decimal(view.get("sortino")), "the same, counting falls only"),
        ("Largest drawdown", _share(view.get("max_drawdown")), "largest fall from a high"),
        ("Longest drawdown", length, span),
        ("Trades", f"{len(trades):,}", None),
        ("Winners", _share(view.get("win_rate")) if trades else NONE, "share of trades with a gain"),
        ("Profit factor", _decimal(view.get("profit_factor")), "gains divided by losses"),
        ("Average trade", money(average, currency), "after commission"),
        ("Average invested", _share(_average_exposure(equity)), "share of the equity"),
    ]


def _month_cell(value: float | None) -> tuple[str, str]:
    if value is None:
        return NONE, ""
    text = _signed(value)
    if text == "0.00%":
        return text, ""
    strength = 1 if abs(value) < 0.02 else 2 if abs(value) < 0.05 else 3  # noqa: PLR2004
    return text, f"{'gain' if value > 0 else 'loss'}-{strength}"


def _months(view: Mapping[str, Any], equity: Sequence[Mapping[str, Any]]) -> list[tuple[int, list[tuple[str, str]]]]:
    start = data.number(view.get("start_equity"))
    if start is None:
        return []
    found = data.monthly_returns([str(r["day"]) for r in equity], start, [float(r["equity"]) for r in equity])
    return [
        (year, [*(_month_cell(value) for value in months), _month_cell(total)])
        for year, (months, total) in sorted(found.items(), reverse=True)
    ]


def _strategy_line(entry: Mapping[str, Any]) -> str:
    version, file = entry.get("version"), entry.get("file")
    if version is not None:
        which = f"version {version}"
    elif file in _BUILT_FILES:
        which = "numbers that are not a saved version"
    else:
        which = "written as code"
    weight = data.number(entry.get("weight"))
    return f"{entry.get('name')}, {which}, weight {weight * 100:g}%" if weight is not None else str(entry.get("name"))


def _repeat(run: data.Run, strategies: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each strategy as it was: in words if it was built, and its numbers."""
    entries = run.entries
    saved = {str(item["strategy"]): item for item in strategies}
    found = []
    for entry in entries:
        name = str(entry.get("name"))
        item = saved.get(name)
        parameters = item["parameters"] if item else entry.get("parameters") or {}
        words: list[str] = []
        if entry.get("file") in _BUILT_FILES and parameters:
            symbols = item["symbols"] if item else [entry.get("symbol", "")]
            single = entry.get("file") == "built_single"
            draft, _ = check_draft(
                {
                    "definition": dict(parameters),
                    "symbol": symbols[0] if single and symbols else "",
                    "schedule": (item["schedule"] if item else entry.get("schedule", "daily")) if single else "daily",
                }
            )
            words = [] if draft is None else draft.describe()
        found.append(
            {
                "title": _strategy_line(entry),
                "words": words,
                "parameters": json.dumps(parameters, indent=2, sort_keys=True),
            }
        )
    return found


def _settings_lines(run: data.Run) -> list[tuple[str, str]]:
    backtest = run.settings.get("backtest") or {}
    risk = run.settings.get("risk") or {}
    costs = (backtest.get("transaction_costs") or {}).get("equities") or TransactionCostConfig().model_dump()
    lines = _cost_lines(costs, backtest.get("default_slippage_bps"), risk.get("entry_collar_pct"))
    limits = [
        ("Daily loss limit (USD)", risk.get("daily_loss_limit_usd")),
        ("Largest position (USD)", risk.get("max_position_size_usd")),
        ("Kill switch at a fall of (%)", risk.get("kill_switch_max_drawdown_pct")),
        ("One symbol at most (% of equity)", risk.get("concentration_limit_pct")),
    ]
    return lines + [(name, f"{float(value):,g}") for name, value in limits if data.number(value) is not None]


def _progress_context(queue: JobQueue, run: data.Run) -> dict[str, object]:
    job = _job_of_run(queue, run.run_id)
    share = job.share if job else None
    return {
        "run": run,
        "percent": None if share is None else math.floor(share * 100),
        "progress_day": _day(run.progress_day),
        "interval": _REFRESH_SECONDS,
    }


@router.get("/backtests/{run_id}")
def result(request: Request, run_id: str) -> HTMLResponse:
    """A run, from what is stored."""
    dashboard, queue = _services(request)
    run = _known(dashboard, run_id)
    currency = _currency(dashboard)
    store = _store(dashboard)
    status = _status(queue, run)
    job = _job_of_run(queue, run_id)
    context: dict[str, object] = {
        "run": run,
        "run_id": run_id,
        "status": status,
        "status_words": _STATUS_WORDS.get(status, status),
        "period": _period(run),
        "strategies": [_strategy_line(entry) for entry in run.entries],
        "job": job,
        "money_in": currency,
        "running": run.status == "running" and status != "failed",
        "finished": status == "finished",
        "repeat_of_release": run.release_id is not None,
    }
    if context["running"]:
        context.update(_progress_context(queue, run))
    strategies = store.strategies(run_id)
    symbols = store.symbols(run_id)
    context.update(
        repeat=_repeat(run, strategies),
        settings_lines=_settings_lines(run),
        symbol_rows=[
            [row["symbol"], row["provider"], _day(row["first_bar"]), _day(row["last_bar"])] for row in symbols
        ],
        code_version=_version_words(run.code_version),
        request_text=json.dumps(run.request, indent=2, sort_keys=True),
    )
    view = run.metrics.get(currency)
    if status == "finished" and isinstance(view, dict):
        equity = store.equity(run_id, currency).get("", [])
        trades = store.trades(run_id)
        chart_symbols = [str(row["symbol"]) for row in symbols]
        first = str(trades[0]["symbol"]) if trades else (chart_symbols[0] if chart_symbols else "")
        context.update(
            figures=_figures(view, equity, trades, currency),
            months=_months(view, equity),
            month_names=[*_MONTHS, "Year"],
            trades=_trades_context(dashboard, run_id, "", "", "", "1", trades),
            signals=_signals_context(dashboard, run_id, "", "1"),
            chart_symbols=chart_symbols,
            chart_symbol=first,
            has_trades=bool(trades),
        )
    elif status == "finished":
        context["finished"] = False
        context["no_figures"] = f"This run holds no figures in {currency}."
    return dashboard.page("backtest.html", "/backtests", 200, **context)


def _version_words(version: str | None) -> str:
    if version is None:
        return "Unknown"
    commit, plus, _ = version.partition("+")
    return f"{commit[:12]}{', with changes that were not committed' if plus else ''}"


@router.get("/parts/backtests/{run_id}/progress")
def progress_part(request: Request, run_id: str) -> Response:
    """How far a running backtest is. When it has ended, the page is loaded again."""
    dashboard, queue = _services(request)
    run = _known(dashboard, run_id)
    if run.status != "running" or _status(queue, run) == "failed":
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    return dashboard.render("parts/backtest_progress.html", **_progress_context(queue, run))


def _finished(dashboard: Dashboard, run_id: str) -> data.Run:
    run = _known(dashboard, run_id)
    if run.status != "finished":
        raise HTTPException(status_code=404)
    return run


# ── Trades ───────────────────────────────────────────────────────────────


def _trades_context(
    dashboard: Dashboard,
    run_id: str,
    strategy: str,
    symbol: str,
    reason: str,
    page: str,
    trades: Sequence[Mapping[str, Any]],
) -> dict[str, object]:
    currency = _currency(dashboard)
    root = _prices_root(dashboard)
    read = _bar_cache(root)
    shown = [
        trade
        for trade in trades
        if strategy in ("", trade["strategy"])
        and symbol in ("", trade["symbol"])
        and reason in ("", trade["exit_reason"])
    ]
    pages = _pages_of(len(shown), _TRADES_PER_PAGE)
    number = min(_page_number(page), pages)
    rows = []
    for trade in shown[(number - 1) * _TRADES_PER_PAGE : number * _TRADES_PER_PAGE]:
        found = _excursion_of(trade, read)
        result = data.trade_result(trade, currency)
        price = str(trade["price_currency"])
        rows.append(
            {
                "strategy": trade["strategy"],
                "symbol": trade["symbol"],
                "side": "Short" if trade["side"] == "short" else "Long",
                "quantity": _count(trade["quantity"]),
                "entry": f"{_day(trade['entry_day'])} at {_money(trade['entry_price'], price)}",
                "exit": f"{_day(trade['exit_day'])} at {_money(trade['exit_price'], price)}",
                "reason": _reason(trade["exit_reason"]),
                "commission": _money(trade[f"commission_{currency.lower()}"], currency),
                "result": money(result, currency),
                "tone": "" if not result else "gain" if result > 0 else "loss",
                "best": NONE if found is None else percent(found.best),
                "worst": NONE if found is None else percent(found.worst),
            }
        )

    def address(target: int) -> str:
        query = {"strategy": strategy, "symbol": symbol, "reason": reason, "page": target}
        return f"/parts/backtests/{run_id}/trades?{urlencode(query)}"

    return {
        "run_id": run_id,
        "rows": rows,
        "total": len(shown),
        "number": number,
        "pages": pages,
        "previous": address(number - 1) if number > 1 else None,
        "following": address(number + 1) if number < pages else None,
        "filtered": bool(strategy or symbol or reason),
        "strategy": strategy,
        "symbol": symbol,
        "reason": reason,
        "strategies": sorted({str(t["strategy"]) for t in trades}),
        "symbols": sorted({str(t["symbol"]) for t in trades}),
        "reasons": sorted({(str(t["exit_reason"]), _reason(t["exit_reason"])) for t in trades}),
        "money_in": currency,
    }


@router.get("/parts/backtests/{run_id}/trades")
def trades_part(
    request: Request, run_id: str, strategy: str = "", symbol: str = "", reason: str = "", page: str = "1"
) -> HTMLResponse:
    """The table of trades, filtered and cut into pages."""
    dashboard, _ = _services(request)
    _finished(dashboard, run_id)
    trades = _store(dashboard).trades(run_id)
    return dashboard.render(
        "parts/backtest_trades.html",
        trades=_trades_context(dashboard, run_id, strategy, symbol, reason, page, trades),
    )


# ── Signals ──────────────────────────────────────────────────────────────


def _order_words(order: Mapping[str, Any], currency: str) -> str:
    action = "Buy" if order["action"] == "BUY" else "Sell"
    text = f"{action} {_count(order['quantity'])}"
    if order["limit_price"] is not None:
        text += f", limit {_money(order['limit_price'], currency)}"
    if order["refused"] is not None:
        return f"{text}: refused, {order['refused']}"
    if data.number(order["filled_quantity"]):
        return f"{text}: {_count(order['filled_quantity'])} filled at {_money(order['fill_price'], currency)}"
    return f"{text}: not filled"


def _signals_context(dashboard: Dashboard, run_id: str, outcome: str, page: str) -> dict[str, object]:
    store = _store(dashboard)
    outcomes = store.outcomes(run_id)
    outcome = outcome if outcome in outcomes else ""
    number = _page_number(page)
    found, total = store.signals(run_id, outcome, number, _SIGNALS_PER_PAGE)
    pages = _pages_of(total, _SIGNALS_PER_PAGE)
    if number > pages:
        number = pages
        found, total = store.signals(run_id, outcome, number, _SIGNALS_PER_PAGE)
    currencies = _price_currencies(_prices_root(dashboard), [str(row["symbol"]) for row in found if row["symbol"]])
    rows = []
    for row in found:
        currency = currencies.get(str(row["symbol"]), "USD")
        wanted = data.number(row["wanted"])
        rows.append(
            {
                "day": _day(row["day"]),
                "strategy": row["strategy"],
                "symbol": row["symbol"] or "The whole list",
                "wanted": NONE if wanted is None else f"{_count(wanted)} shares",
                "close": NONE if row["last_close"] is None else _money(row["last_close"], currency),
                "outcome": _OUTCOME_WORDS.get(str(row["outcome"]), str(row["outcome"])),
                "why": row["reason"] or "",
                "orders": [_order_words(order, currency) for order in row["orders"]],
            }
        )

    def address(target: int) -> str:
        return f"/parts/backtests/{run_id}/signals?{urlencode({'outcome': outcome, 'page': target})}"

    return {
        "run_id": run_id,
        "rows": rows,
        "total": total,
        "number": number,
        "pages": pages,
        "previous": address(number - 1) if number > 1 else None,
        "following": address(number + 1) if number < pages else None,
        "outcome": outcome,
        "outcomes": [(value, _OUTCOME_WORDS.get(value, value)) for value in outcomes],
    }


@router.get("/parts/backtests/{run_id}/signals")
def signals_part(request: Request, run_id: str, outcome: str = "", page: str = "1") -> HTMLResponse:
    """The table of signals, filtered and cut into pages."""
    dashboard, _ = _services(request)
    _finished(dashboard, run_id)
    return dashboard.render("parts/backtest_signals.html", signals=_signals_context(dashboard, run_id, outcome, page))


# ── Data of the charts ───────────────────────────────────────────────────


@router.get("/parts/backtests/{run_id}/equity")
def equity_part(request: Request, run_id: str, page: str = "1") -> HTMLResponse:
    """The values of the equity chart as a table."""
    dashboard, _ = _services(request)
    _finished(dashboard, run_id)
    currency = _currency(dashboard)
    equity = _store(dashboard).equity(run_id, currency)
    portfolio = equity.pop("", [])
    pages = _pages_of(len(portfolio), _DAYS_PER_PAGE)
    number = min(_page_number(page), pages)
    part = slice((number - 1) * _DAYS_PER_PAGE, number * _DAYS_PER_PAGE)
    falls: list[float] = []
    if portfolio:
        run = _known(dashboard, run_id)
        start = data.number((run.metrics.get(currency) or {}).get("start_equity"))
        falls = data.drawdowns(start or float(portfolio[0]["equity"]), [float(r["equity"]) for r in portfolio])
    names = list(equity) if len(equity) > 1 else []
    by_day = {name: {row["day"]: row["equity"] for row in equity[name]} for name in names}
    rows = [
        [
            _day(row["day"]),
            _money(row["equity"], currency),
            percent(fall),
            *(_money(by_day[name].get(row["day"]), currency) for name in names),
        ]
        for row, fall in zip(portfolio[part], falls[part], strict=True)
    ]
    address = f"/parts/backtests/{run_id}/equity?page="
    return dashboard.render(
        "parts/backtest_equity.html",
        columns=["Day", "Portfolio", "Drawdown", *names],
        rows=rows,
        number=number,
        pages=pages,
        previous=f"{address}{number - 1}" if number > 1 else None,
        following=f"{address}{number + 1}" if number < pages else None,
    )


@router.get("/backtests/{run_id}/curves")
def curves(request: Request, run_id: str) -> JSONResponse:
    """The equity curves in the currency of the switch: return and profit since the start, and drawdown."""
    dashboard, _ = _services(request)
    run = _finished(dashboard, run_id)
    currency = _currency(dashboard)
    store = _store(dashboard)
    equity = store.equity(run_id, currency)
    portfolio = equity.pop("", [])
    strategies = store.strategies(run_id)
    days = [str(row["day"]) for row in portfolio]

    def series(name: str, rows: Sequence[Mapping[str, Any]], start: float) -> dict[str, object]:
        values = {str(row["day"]): float(row["equity"]) for row in rows}
        found = [values.get(day) for day in days]
        known = [value for value in found if value is not None]
        falls = iter(data.drawdowns(start, known))
        return {
            "name": name,
            "return": [None if v is None else round((v / start - 1) * 100, 6) for v in found],
            "profit": [None if v is None else round(v - start, 2) for v in found],
            "drawdown": [None if v is None else round(next(falls) * 100, 6) for v in found],
        }

    start = data.number((run.metrics.get(currency) or {}).get("start_equity"))
    lines = []
    if len(strategies) > 1:
        for item in strategies:
            own = data.number((item["metrics"].get(currency) or {}).get("start_equity"))
            if own:
                lines.append(series(str(item["strategy"]), equity.get(str(item["strategy"]), []), own))
    return JSONResponse(
        {
            "currency": currency,
            "days": days,
            "portfolio": series("Portfolio", portfolio, start) if start else None,
            "strategies": lines,
        }
    )


@router.get("/backtests/{run_id}/excursions")
def excursions(request: Request, run_id: str) -> JSONResponse:
    """The best and worst point of each trade, in percent of its entry price."""
    dashboard, _ = _services(request)
    _finished(dashboard, run_id)
    currency = _currency(dashboard)
    read = _bar_cache(_prices_root(dashboard))
    points, missing = [], 0
    trades = _store(dashboard).trades(run_id)
    for trade in trades[-_MAX_POINTS:]:
        found = _excursion_of(trade, read)
        result = data.trade_result(trade, currency)
        if found is None or result is None:
            missing += 1
            continue
        points.append(
            {
                "best": round(found.best * 100, 4),
                "worst": round(found.worst * 100, 4),
                "winner": result > 0,
                "text": f"{trade['symbol']}, {_day(trade['entry_day'])} to {_day(trade['exit_day'])}, "
                f"{money(result, currency)}",
            }
        )
    notes = []
    if missing:
        notes.append(f"{missing} trades have no stored prices for their days and are not shown.")
    if len(trades) > _MAX_POINTS:
        notes.append(f"The newest {_MAX_POINTS:,} of {len(trades):,} trades are shown.")
    return JSONResponse({"points": points, "note": " ".join(notes)})


def _data_hash(bars: pd.DataFrame) -> str:
    """As ``strategy_runs`` computes it for the bars of a run."""
    return hashlib.sha256(bars.to_csv(lineterminator="\n").encode()).hexdigest()


@router.get("/parts/backtests/{run_id}/chart")
def chart_part(request: Request, run_id: str, symbol: str = "") -> HTMLResponse:
    """The price chart of another symbol of the run."""
    dashboard, _ = _services(request)
    _finished(dashboard, run_id)
    known = [str(row["symbol"]) for row in _store(dashboard).symbols(run_id)]
    if symbol not in known:
        raise HTTPException(status_code=404)
    return dashboard.render("parts/backtest_chart.html", run_id=run_id, chart_symbol=symbol)


@router.get("/backtests/{run_id}/bars")
def bars_of_run(request: Request, run_id: str, symbol: str = "") -> Response:
    """The daily bars of one symbol over the days of the run, with its trades."""
    dashboard, _ = _services(request)
    run = _finished(dashboard, run_id)
    store = _store(dashboard)
    saved = next((row for row in store.symbols(run_id) if row["symbol"] == symbol), None)
    if saved is None or not SYMBOL_PATTERN.fullmatch(symbol):
        raise HTTPException(status_code=404)
    try:
        # The bars that the run read, whatever provider they came from.
        stored = ParquetStore(_prices_root(dashboard)).read(symbol, "STK", "1 day")
    except READ_ERRORS as exc:
        return JSONResponse({"error": f"The stored prices of {symbol} cannot be read: {exc}"}, status_code=422)
    if stored is None or not saved["first_bar"] or not run.last_day:
        return JSONResponse({"error": f"There are no stored prices of {symbol} any more."}, status_code=422)
    first, last = date.fromisoformat(saved["first_bar"]), date.fromisoformat(run.last_day)
    window = stored[[first <= stamp.date() <= last for stamp in stored.index]]
    note = f"Daily prices from {saved['provider']}, over the days of the run."
    if _data_hash(window) != saved["data_hash"]:
        note += " The stored prices have changed since this run, so the chart can differ from what it used."
    currency = _currency(dashboard)
    points = []
    for stamp, o, h, low, c, volume in real_bars(window)[["open", "high", "low", "close", "volume"]].itertuples(
        name=None
    ):
        point = {"time": chart_time(stamp, True), "open": o, "high": h, "low": low, "close": c}
        if math.isfinite(volume):
            point["volume"] = volume
        points.append(point)
    marks = []
    for trade in store.trades(run_id):
        if trade["symbol"] != symbol:
            continue
        long = trade["side"] != "short"
        price = str(trade["price_currency"])
        result = data.trade_result(trade, currency)
        outcome = NONE if result is None else f"{'gain' if result > 0 else 'loss'} {money(result, currency)}"
        marks.append(
            {
                "time": trade["entry_day"],
                "buy": long,
                "kind": "entry",
                "text": f"{'Bought' if long else 'Sold short'} at {_money(trade['entry_price'], price)} "
                f"({trade['strategy']})",
            }
        )
        marks.append(
            {
                "time": trade["exit_day"],
                "buy": not long,
                "kind": "gain" if result is not None and result > 0 else "loss",
                "text": f"{'Sold' if long else 'Bought back'} at {_money(trade['exit_price'], price)}, "
                f"{_reason(trade['exit_reason']).lower()}, {outcome}",
            }
        )
    marks.sort(key=lambda mark: str(mark["time"]))
    return JSONResponse({"daily": True, "bars": points, "markers": [], "trades": marks, "note": note})

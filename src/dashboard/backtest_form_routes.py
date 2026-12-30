"""The form of a new backtest: its checks, its start and the downloads that it offers (R10, R11).

The dashboard computes no signals and runs no backtest. The form is written as the
JSON request of ``research.py strategy-backtest``, which the queue of jobs runs.
"""

from __future__ import annotations

import json
import logging
import math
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
from src.core.definitions import DefinitionStore, StoredDefinition
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.backtest_shared import (
    BUILT_FILES,
    backtest_store,
    cost_lines,
    day_words,
    known_run,
    prices_root,
    services,
)
from src.dashboard.jobs import DOWNLOAD_PRICES, DOWNLOAD_RATES, STRATEGY_BACKTEST
from src.dashboard.price_data import READ_ERRORS
from src.dashboard.security import error_response
from src.data.historical.parquet_store import ParquetStore
from src.strategy.building import check_draft


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from starlette.responses import HTMLResponse

    from src.dashboard import backtest_data as data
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
        self.root = prices_root(dashboard)
        self.names = [item.name for item in self.definitions.newest()]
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
        if wanted:
            first = start or datetime.now(UTC).date() - timedelta(days=365 * _DEFAULT_YEARS)
            days_back = math.ceil(((needed or 0) + EXTRA_BARS) * 365 / 252) + 10
            row.download = ",".join(wanted[:_MAX_DOWNLOAD_SYMBOLS]), f"{first - timedelta(days=days_back):%Y%m%d}"


def _what_is_stored(
    found: _Stored, needed: int | None, ranked: bool, start: date | None, end: date | None
) -> tuple[str, list[str], str | None]:
    """In words what is stored of a symbol, what a run would miss, and why it cannot run at all.

    What stops the run is said in the last of the three only, so that no page says it twice.
    """
    days = found.days
    if not days:
        text = found.problem or "no daily prices stored"
        return text, [], f"{text}. Download them first."
    problems: list[str] = []
    error = None
    if start is not None:
        before = sum(day < start for day in days)
        if days[-1] < start:
            error = "the stored prices end before the start. Download more."
        elif needed is not None and len(days) <= needed:
            short = f"the strategy needs more than {needed} days of prices, and there are {len(days)}"
            if ranked:
                problems.append(short)
            else:
                error = f"{short}. Download more."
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
    elif any(row.values.name for row in form.rows) and all(weight is not None for weight in weights):
        form.weights = f"{total:f}% of the money is given to strategies. {Decimal(100) - total:f}% stays in cash."

    _check_rates(form, prices_root(dashboard), start)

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
    }
    return rows, fields


def _assumptions(dashboard: Dashboard) -> list[tuple[str, str]]:
    research = dashboard.settings.research
    costs = research.backtest.transaction_costs.get("equities", TransactionCostConfig())
    return cost_lines(costs.model_dump(), research.backtest.default_slippage_bps, research.risk.entry_collar_pct)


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
    dashboard, _ = services(request)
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
    dashboard, _ = services(request)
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

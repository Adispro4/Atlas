"""The Data page: the stored prices, their chart, the import of a file and the comparison of providers."""

from __future__ import annotations

import hashlib
import logging
import math
import re
import secrets
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, BinaryIO
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Query, Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from src.core.const import VALID_BAR_SIZES
from src.core.definitions import DefinitionStore
from src.dashboard import backtest_form_routes, preview_routes
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.navigation import Page, Section
from src.dashboard.price_data import (
    DAILY_SIZES,
    READ_ERRORS,
    PriceData,
    PriceDataError,
    Series,
    chart_time,
    difference_points,
    real_bars,
)
from src.dashboard.security import error_response
from src.data.historical import import_checks as checks
from src.data.historical.compare_providers import compare
from src.data.historical.importing import import_file, inspect_file
from src.data.historical.ingest import IngestConfig
from src.data.historical.providers import IBKR
from src.strategy.building import check_draft
from src.strategy.signal_differences import symbols_of


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    import pandas as pd
    from starlette.responses import HTMLResponse, Response

    from src.dashboard.price_data import Finding, Gap, SkippedRange
    from src.dashboard.rendering import Dashboard
    from src.data.historical.import_preview import ImportPreview


__all__: list[str] = ["MAX_UPLOAD_BYTES", "PAGES", "DataPages", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

PAGES: tuple[Page, ...] = (Page("Data", "/data", Section.RESEARCH),)

router = APIRouter()

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
_FORM_OVERHEAD_BYTES = 1024 * 1024
_EXTENSIONS: tuple[str, ...] = (".csv", ".tsv", ".xlsx", ".parquet")
_UPLOAD_ID = re.compile(r"[0-9a-f]{32}")
_UPLOAD_MAX_AGE_SECONDS = 86_400
_MAX_PAGE_DIGITS = 9
_CHUNK = 1024 * 1024
_PER_PAGE = 50
_MAX_BARS = 20_000
_MAX_MARKERS = 200
_MAX_GAPS = 200
_RECENT = 20
_MAX_SIGNAL_DAYS = 200
_SIGNAL_SIZE = "1 day"
"""Built strategies trade on daily bars, so only those are compared for signals."""
_SYMBOL = re.compile(r"(?![. ])[^\[\]]*(?<![. ])")
"""A symbol names a folder, so it neither starts nor ends with a dot or a space."""

_SORTS: dict[str, tuple[str, Callable[[Series], Any]]] = {
    "symbol": ("Symbol", lambda s: s.symbol.casefold()),
    "provider": ("Provider", lambda s: s.provider),
    "bar_size": ("Bar size", lambda s: s.bar_size),
    "first": ("From", lambda s: s.first),
    "last": ("To", lambda s: s.last),
    "bars": ("Bars", lambda s: s.bars),
    "currency": ("Currency", lambda s: s.currency),
    "age": ("Age", lambda s: s.behind),
}

_TEXT_FIELDS: tuple[str, ...] = (
    "symbol",
    "provider",
    "currency",
    "bar_size",
    "preset",
    "date_order",
    "timezone",
    "delimiter",
    "file_symbol",
    "overlap_policy",
    "timestamp_col",
    "open_col",
    "high_col",
    "low_col",
    "close_col",
    "volume_col",
)
_ERROR_FIELDS: tuple[str, ...] = (
    "file",
    "symbol",
    "provider",
    "currency",
    "bar_size",
    "preset",
    "date_order",
    "timezone",
    "delimiter",
    "splits",
    "official_daily",
    "file_symbol",
    "columns",
    "overlap_policy",
)
_DELIMITERS: dict[str, str] = {"comma": ",", "semicolon": ";", "tab": "\t", "pipe": "|"}

# The import's messages name the options of the command line. On the page they are fields.
_WORDS: tuple[tuple[str, str], ...] = (
    (r"Give it with --currency, such as --currency USD", 'Enter it under "Currency", such as USD'),
    (r"--currency says", '"Currency" says'),
    (r"Say which with --date-order dmy or mdy", 'Say which under "Date order"'),
    (r"--date-order dmy", '"Date order: day first"'),
    (r"--date-order mdy", '"Date order: month first"'),
    (r"Choose one with --file-symbol", 'Choose one under "Symbol in the file"'),
    (r"--file-symbol (\S+) was given", r'"Symbol in the file" is \1'),
    (
        r"say where the prices come from with --provider, such as --provider yahoo\.",
        'Say under "Provider" where the prices come from, such as yahoo.',
    ),
    (r"Give another --provider\.", "Give another provider."),
    (r"use --preset databento for them", 'choose the layout "Databento" for them'),
    (r"give --official-daily", 'tick "Official daily bars"'),
    (r"Use --merge or --overwrite\.", 'Choose what to do under "Bars that are already stored".'),
    (r"Use --overwrite to replace entirely\.", 'To replace them, choose so under "Bars that are already stored".'),
    (
        r"Provide --timezone flag with IANA timezone identifier \(e\.g\., US/Eastern\)\.",
        'Enter it under "Time zone", such as America/New_York.',
    ),
)
# Which field a message is about. The first that fits counts.
_FIELD_HINTS: tuple[tuple[str, str], ...] = (
    ("--provider", "provider"),
    ("--date-order", "date_order"),
    ("day/month", "date_order"),
    ("--file-symbol", "file_symbol"),
    ("--official-daily", "official_daily"),
    ("--preset", "preset"),
    ("--merge", "overlap_policy"),
    ("--overwrite", "overlap_policy"),
    ("--timezone", "timezone"),
    ("time zone", "timezone"),
    ("timezone:", "timezone"),
    ("currency", "currency"),
    ("Cannot resolve columns", "columns"),
    ("Override column", "columns"),
    ("Multiple columns", "columns"),
    ("split", "splits"),
    ("delimiter", "delimiter"),
    ("file extension", "file"),
)


def _web_words(message: str) -> str:
    for pattern, replacement in _WORDS:
        message = re.sub(pattern, replacement, message)
    return message[:1].upper() + message[1:]


def _field_of(message: str) -> str | None:
    return next((field for hint, field in _FIELD_HINTS if hint in message), None)


@dataclass(frozen=True)
class _Upload:
    """What the server remembers of a previewed file. The page only holds its random id."""

    folder: Path
    path: Path
    digest: str
    name: str
    options: IngestConfig
    bars: int
    chart: tuple[Path, str] | None
    """The storage folder with the bars of the file alone, and their provider."""


def _splits(text: str) -> tuple[list[checks.Split], list[str]]:
    """The splits that are written one per line, and what is wrong with the other lines."""
    splits: list[checks.Split] = []
    wrong: list[str] = []
    for line in filter(None, map(str.strip, text.splitlines())):
        try:
            splits.append(checks.parse_split(line))
        except checks.ImportRefusedError as exc:
            wrong.append(str(exc))
    return splits, wrong


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class DataPages:
    """What the Data routes need, one for each running dashboard. Removes old uploads when it is made."""

    def __init__(self, dashboard: Dashboard) -> None:
        settings = dashboard.settings
        research = settings.research
        self.dashboard = dashboard
        self.storage_root = Path(research.storage.historical_data_path).resolve()
        registry = Path(research.storage.strategy_registry_db).resolve()
        self.prices = PriceData(self.storage_root, registry, research.data, research.execution)
        self.uploads = settings.own_database.resolve().parent / "uploads"
        self.records: dict[str, _Upload] = {}
        self._guard = threading.Lock()
        self._remove_old_uploads()

    # ── uploads ──────────────────────────────────────────────────────────

    def _remove_old_uploads(self) -> None:
        try:
            folders = list(self.uploads.iterdir()) if self.uploads.is_dir() else []
            oldest = time.time() - _UPLOAD_MAX_AGE_SECONDS
            for folder in folders:
                if folder.stat(follow_symlinks=False).st_mtime < oldest:
                    self.delete_folder(folder)
        except OSError as exc:
            logger.warning("Old uploads could not be removed: %s", exc, extra=_DOMAIN)

    def delete_folder(self, folder: Path) -> None:
        """Delete one upload. Only a folder that an upload made, directly inside the uploads folder, is ever deleted."""
        if folder.parent != self.uploads or not _UPLOAD_ID.fullmatch(folder.name):
            return
        if folder.is_symlink() or not folder.is_dir():
            return
        shutil.rmtree(folder, ignore_errors=True)

    def take(self, upload_id: str) -> _Upload | None:
        with self._guard:
            return self.records.pop(upload_id, None)

    # ── preview ──────────────────────────────────────────────────────────

    def preview(self, source: BinaryIO, filename: str, values: Mapping[str, str]) -> HTMLResponse:
        """Store the file in a folder of its own, and say what an import of it would do."""
        if (previous := self.take(values.get("replaces", ""))) is not None:
            self.delete_folder(previous.folder)
        name = re.split(r"[/\\]", filename)[-1]
        suffix = Path(name).suffix.lower()
        if suffix not in _EXTENSIONS:
            message = f"Choose a file ending in {', '.join(_EXTENSIONS)}."
            return self.refused({"file": [message]})

        upload_id = secrets.token_hex(16)
        folder = self.uploads / upload_id
        folder.mkdir(parents=True)
        keep = False
        try:
            path = folder / f"upload{suffix}"
            digest = self._save(source, path)
            options, errors = self._options(path, values)
            if options is None:
                return self.refused(errors)
            try:
                preview = inspect_file(options, self.storage_root, self.prices.data)
            except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
                logger.warning("Preview of %s failed: %s", name, exc, extra=_DOMAIN)
                return self.refused({"file": [f"The file cannot be read: {exc}"]})
            chart = self._trial_store(options, preview, folder / "trial")
            record = _Upload(folder, path, digest, name, options, preview.bars, chart)
            with self._guard:
                self.records[upload_id] = record
            keep = True
            return self._preview_part(upload_id, record, preview)
        finally:
            if not keep:
                self.delete_folder(folder)

    @staticmethod
    def _save(source: BinaryIO, path: Path) -> str:
        digest = hashlib.sha256()
        size = 0
        with path.open("xb") as target:
            while chunk := source.read(_CHUNK):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413)
                digest.update(chunk)
                target.write(chunk)
        return digest.hexdigest()

    @staticmethod
    def _options(path: Path, values: Mapping[str, str]) -> tuple[IngestConfig | None, dict[str, list[str]]]:
        """The options of the import from the fields of the form, or what is wrong with each field."""
        errors: dict[str, list[str]] = {}
        given: dict[str, object] = {}
        for field in _TEXT_FIELDS:
            if text := values.get(field, "").strip():
                given[field] = text
        for field in ("symbol", "bar_size"):
            given.setdefault(field, "")
        given["official_daily"] = bool(values.get("official_daily"))
        if "currency" in given:
            given["currency"] = str(given["currency"]).upper()
        if not _SYMBOL.fullmatch(str(given["symbol"])):
            errors["symbol"] = ["A symbol does not start or end with a dot or a space, and has no brackets."]
        if delimiter := given.get("delimiter"):
            if delimiter in _DELIMITERS:
                given["delimiter"] = _DELIMITERS[str(delimiter)]
            else:
                errors["delimiter"] = ["Choose one of the separators."]
        splits, wrong = _splits(values.get("splits", ""))
        if wrong:
            errors["splits"] = wrong
        try:
            options = IngestConfig(file_path=path, splits=tuple(splits), **given)  # type: ignore[arg-type]
        except ValidationError as exc:
            for fault in exc.errors():
                field = str(fault["loc"][0])
                field = "columns" if field.endswith("_col") else field
                errors.setdefault(field, []).append(fault["msg"].removeprefix("Value error, "))
            return None, errors
        return (None if errors else options), errors

    def _trial_store(self, options: IngestConfig, preview: ImportPreview, root: Path) -> tuple[Path, str] | None:
        """Import the file into an empty store of its own, so that the page can draw all of its bars."""
        if not preview.bars:
            return None
        provider = preview.provider if preview.provider not in (None, IBKR) else "preview"
        trial = options.model_copy(update={"provider": provider, "skip_normalize": True})
        try:
            result = import_file(trial, root, self.prices.data)
        except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
            logger.warning("No chart of the previewed file: %s", exc, extra=_DOMAIN)
            return None
        return (root, str(provider)) if result.success else None

    def _preview_part(self, upload_id: str, record: _Upload, preview: ImportPreview) -> HTMLResponse:
        errors: dict[str, list[str]] = {}
        problems = []
        for message in preview.problems:
            words = _web_words(message)
            problems.append(words)
            if (field := _field_of(message)) is not None:
                errors.setdefault(field, []).append(words)
        rows = preview.first_bars + [row for row in preview.last_bars if row not in preview.first_bars]
        return self.dashboard.render(
            "parts/data_preview.html",
            preview=preview,
            upload_id=upload_id,
            name=record.name,
            rows=rows,
            problems=problems,
            warnings=[_web_words(text) for text in preview.warnings],
            chart=f"/data/import/{upload_id}/bars" if record.chart else None,
            replacing=record.options.overlap_policy == "overwrite" and preview.overlap is not None,
            errors=errors,
            fields=_ERROR_FIELDS,
        )

    def refused(self, errors: dict[str, list[str]]) -> HTMLResponse:
        errors = {
            field if field in _ERROR_FIELDS else "file": [_web_words(t) for t in texts]
            for field, texts in errors.items()
        }
        return self.dashboard.render("parts/data_refused.html", errors=errors, fields=_ERROR_FIELDS)

    # ── import ───────────────────────────────────────────────────────────

    def save(self, request: Request, upload_id: str) -> HTMLResponse:
        """Import the previewed file with the options of its preview, and delete the upload."""
        record = self.take(upload_id)
        if record is None:
            return self.dashboard.render(
                "parts/data_saved.html", done=False, result="This preview is no longer there. Preview the file again."
            )
        options = record.options
        provider = options.provider or ("databento" if options.preset == "databento" else "unknown")

        def run() -> str:
            if not record.path.is_file() or _digest(record.path) != record.digest:
                msg = "The uploaded file changed since the preview. Preview it again."
                raise ActionRefused(msg)
            result = import_file(options, self.storage_root, self.prices.data)
            if not result.success:
                raise ActionRefused(_web_words(result.error_message or "The file cannot be imported."))
            return f"Imported {result.rows_imported} bars of {options.symbol} from {provider}."

        try:
            outcome = self.dashboard.actions.run(
                request_info(request),
                "data.import",
                f"{provider}/{options.symbol}/{options.bar_size}",
                {"file": record.name, "bars": record.bars, "stored bars": options.overlap_policy},
                run,
            )
        finally:
            self.delete_folder(record.folder)
        query = urlencode(
            {"provider": provider, "symbol": options.symbol, "bar_size": options.bar_size, "sec_type": options.sec_type}
        )
        done = outcome.status == "done"
        return self.dashboard.render(
            "parts/data_saved.html", done=done, result=outcome.result, link=f"/data/series?{query}" if done else None
        )


def _pages(request: Request) -> DataPages:
    result: DataPages = request.app.state.data_pages
    return result


# ── formatting ───────────────────────────────────────────────────────────


def _day(value: date | None) -> str:
    return "\u2013" if value is None else f"{value.day} {value:%b %Y}"


def _age(series: Series) -> str:
    if series.behind is None:
        return "\u2013"
    if series.behind == 0:
        return "Up to date"
    return f"{series.behind:,} session{'' if series.behind == 1 else 's'} behind"


def _series_url(series: Series, base: str = "/data/series") -> str:
    query = {
        "provider": series.provider,
        "symbol": series.symbol,
        "bar_size": series.bar_size,
        "sec_type": series.sec_type,
    }
    return f"{base}?{urlencode(query)}"


def _compare_url(series: Series, other: str) -> str:
    query = {
        "symbol": series.symbol,
        "bar_size": series.bar_size,
        "sec_type": series.sec_type,
        "first": series.provider,
        "second": other,
    }
    return f"/data/compare?{urlencode(query)}"


# ── list ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Row:
    series: Series
    url: str
    first: str
    last: str
    age: str
    comparisons: list[tuple[str, str]]
    """The other providers that have the same series, with the address of the comparison."""


@router.get("/data")
def data_list(
    request: Request,
    q: str = "",
    provider: str = "",
    bar_size: str = "",
    sort: str = "symbol",
    direction: Annotated[str, Query(alias="dir")] = "asc",
    page: str = "1",
) -> HTMLResponse:
    """The stored series, searched, filtered, sorted and cut into pages on the server."""
    pages = _pages(request)
    listing = pages.prices.listing()
    sort = sort if sort in _SORTS else "symbol"
    direction = direction if direction in ("asc", "desc") else "asc"
    wanted = q.strip().casefold()
    shown = [
        item
        for item in listing.series
        if wanted in item.symbol.casefold() and provider in ("", item.provider) and bar_size in ("", item.bar_size)
    ]
    key = _SORTS[sort][1]
    known = [item for item in shown if key(item) is not None]
    known.sort(key=key, reverse=direction == "desc")
    shown = known + [item for item in shown if key(item) is None]  # no value: last, in either direction

    last_page = max(1, math.ceil(len(shown) / _PER_PAGE))
    number = (
        min(max(int(page), 1), last_page) if page.isascii() and page.isdigit() and len(page) <= _MAX_PAGE_DIGITS else 1
    )
    filters = {"q": q.strip(), "provider": provider, "bar_size": bar_size}

    def address(**changes: object) -> str:
        values = {**filters, "sort": sort, "dir": direction, "page": number, **changes}
        return f"/data?{urlencode(values)}"

    columns = [
        {
            "title": title,
            "url": address(sort=name, dir="desc" if name == sort and direction == "asc" else "asc", page=1),
            "sorted": ("ascending" if direction == "asc" else "descending") if name == sort else None,
        }
        for name, (title, _) in _SORTS.items()
    ]
    everything = list(listing.series)
    rows = [
        _Row(
            item,
            _series_url(item),
            _day(item.first),
            _day(item.last),
            _age(item),
            [(other, _compare_url(item, other)) for other in _others(item, everything)],
        )
        for item in shown[(number - 1) * _PER_PAGE : number * _PER_PAGE]
    ]
    context: dict[str, Any] = {
        "rows": rows,
        "columns": columns,
        "problems": listing.problems,
        "total": len(listing.series),
        "matching": len(shown),
        "page": number,
        "last_page": last_page,
        "previous": address(page=number - 1) if number > 1 else None,
        "following": address(page=number + 1) if number < last_page else None,
        "sort": sort,
        "direction": direction,
    }
    if request.headers.get("hx-request") == "true":
        return pages.dashboard.render("parts/data_list.html", **context)
    return pages.dashboard.page(
        "data.html",
        "/data",
        filters=filters,
        providers=sorted({item.provider for item in listing.series}),
        bar_sizes=sorted({item.bar_size for item in listing.series}),
        **context,
    )


# ── one series ───────────────────────────────────────────────────────────


def _find(pages: DataPages, provider: str, symbol: str, bar_size: str, sec_type: str) -> tuple[Series, list[Series]]:
    """The stored series with these values, and all series. 404 for anything else: no path is built from a request."""
    series = pages.prices.listing().series
    wanted = (provider, symbol, bar_size, sec_type)
    for item in series:
        if item.key == wanted:
            return item, list(series)
    raise HTTPException(404)


def _others(series: Series, everything: list[Series]) -> list[str]:
    """The other providers that have the same series."""
    return [item.provider for item in everything if item.key[1:] == series.key[1:] and item.provider != series.provider]


def _number(value: object) -> str:
    return f"{float(value):,.4f}".rstrip("0").rstrip(".")  # type: ignore[arg-type]


@router.get("/data/series")
def data_series(
    request: Request, provider: str = "", symbol: str = "", bar_size: str = "", sec_type: str = "STK"
) -> HTMLResponse:
    """One series: its facts, chart, gaps, findings and accepted jumps."""
    pages = _pages(request)
    series, everything = _find(pages, provider, symbol, bar_size, sec_type)
    daily = series.bar_size in DAILY_SIZES
    zone = pages.dashboard.settings.time_zone

    def moment(value: datetime) -> str:
        if daily:
            return _day(value)
        local = value.astimezone(zone)
        return f"{_day(local)}, {local:%H:%M}"

    problems: list[str] = [] if series.problem is None else [series.problem]
    recent: list[list[str]] = []
    gaps: list[Gap] = []
    skipped: list[SkippedRange] = []
    findings: list[Finding] | None = None
    accepted: list[date] = []
    readable = False
    try:
        bars = pages.prices.read(series)
    except PriceDataError as exc:
        if str(exc) not in problems:
            problems.append(str(exc))
    else:
        readable = True
        real = real_bars(bars)
        for stamp, bar in real.tail(_RECENT).iloc[::-1].iterrows():
            values = [_number(bar[name]) for name in ("open", "high", "low", "close")]
            volume = f"{bar['volume']:,.0f}" if math.isfinite(bar["volume"]) else "\u2013"
            recent.append([moment(stamp.to_pydatetime()), *values, volume])
        gaps, skipped, gap_problems = pages.prices.gaps(series, bars)
        problems += gap_problems
        accepted, problem = pages.prices.accepted_jumps(series.symbol)
        if problem:
            problems.append(problem)
        try:
            findings = pages.prices.findings(series, bars, accepted)
        except PriceDataError as exc:
            problems.append(str(exc))

    found = None
    if findings is not None:
        found = [
            [_day(f.day), "" if f.move is None else f"{f.move:+.1f}%", f.text[:1].upper() + f.text[1:]]
            for f in findings
        ]
    return pages.dashboard.page(
        "data_series.html",
        "/data",
        series=series,
        zone=zone.key,
        first=_day(series.first),
        last=_day(series.last),
        age=_age(series),
        problems=problems,
        chart=_series_url(series, "/data/bars") if readable else None,
        recent=recent,
        gap_rows=[[moment(gap.time), gap.kind] for gap in gaps[:_MAX_GAPS]],
        gap_count=len(gaps),
        skipped=[[item.start[:10], item.end[:10], item.reason] for item in skipped],
        findings=found,
        accepted=[_day(day) for day in accepted],
        comparisons=[(other, _compare_url(series, other)) for other in _others(series, everything)],
    )


def _bars_json(bars: pd.DataFrame, daily: bool, marks: Sequence[tuple[date, str]]) -> JSONResponse:
    """The newest bars for the chart, with a marker for each finding among them."""
    real = real_bars(bars)
    note = None
    if len(real) > _MAX_BARS:
        note = f"The chart shows the newest {_MAX_BARS:,} of {len(real):,} bars."
        real = real.iloc[-_MAX_BARS:]
    points = []
    for stamp, o, h, low, c, volume in real[["open", "high", "low", "close", "volume"]].itertuples(name=None):
        point = {"time": chart_time(stamp, daily), "open": o, "high": h, "low": low, "close": c}
        if math.isfinite(volume):
            point["volume"] = volume
        points.append(point)

    days = [stamp.date() for stamp in real.index]
    markers: dict[int, list[str]] = {}
    position = 0
    for day, text in sorted(marks):
        while position < len(days) and days[position] < day:
            position += 1
        if position < len(days) and day >= days[0]:
            markers.setdefault(position, []).append(text)
    shown = sorted(markers.items())[-_MAX_MARKERS:]
    return JSONResponse(
        {
            "daily": daily,
            "bars": points,
            "markers": [{"time": points[i]["time"], "text": "; ".join(texts)} for i, texts in shown],
            "note": note,
        }
    )


@router.get("/data/bars")
def data_bars(
    request: Request, provider: str = "", symbol: str = "", bar_size: str = "", sec_type: str = "STK"
) -> Response:
    """The bars of one series as JSON."""
    pages = _pages(request)
    series, _ = _find(pages, provider, symbol, bar_size, sec_type)
    try:
        bars = pages.prices.read(series)
        accepted, _problem = pages.prices.accepted_jumps(series.symbol)
        findings = pages.prices.findings(series, bars, accepted)
    except PriceDataError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return _bars_json(bars, series.bar_size in DAILY_SIZES, [(f.day, f.text) for f in findings or []])


# ── comparison ───────────────────────────────────────────────────────────


def _pair(
    pages: DataPages, symbol: str, bar_size: str, sec_type: str, first: str, second: str
) -> tuple[Series, Series, list[str]]:
    """Both series, and every provider that has this one. 404 unless both are stored and differ."""
    one, everything = _find(pages, first, symbol, bar_size, sec_type)
    two, _ = _find(pages, second, symbol, bar_size, sec_type)
    if first == second:
        raise HTTPException(404)
    return one, two, sorted([one.provider, *_others(one, everything)])


@router.get("/data/compare")
def data_compare(
    request: Request,
    symbol: str = "",
    bar_size: str = "",
    first: str = "",
    second: str = "",
    sec_type: str = "STK",
) -> HTMLResponse:
    """How the stored prices of two providers differ."""
    pages = _pages(request)
    one, _, providers = _pair(pages, symbol, bar_size, sec_type, first, second)
    result = None
    problem = None
    try:
        result = compare(pages.storage_root, symbol, first, second, bar_size, sec_type)
    except READ_ERRORS as exc:
        problem = f"The prices cannot be compared: {exc}"
    largest = []
    factor = None
    if result is not None:
        largest = [
            [row["day"][:16].replace("T", " "), _number(row["first"]), _number(row["second"]),
             f"{row['difference']:+.2%}"]
            for row in result.largest_days
        ]  # fmt: skip
        if result.factor is not None:
            factor = (
                f"From {str(result.factor_from)[:10]} to {str(result.factor_to)[:10]}, {second} is about "
                f"{result.factor:.4g} times {first}. A split that one of them lacks, or another unit, "
                "looks like this."
            )
    query = {"symbol": symbol, "bar_size": bar_size, "sec_type": sec_type, "first": first, "second": second}
    signals = bar_size == _SIGNAL_SIZE and sec_type == "STK"
    strategies: list[str] = []
    strategies_problem = None
    if signals:
        try:
            strategies = _strategies_using(pages, symbol)
        except sqlite3.Error as exc:
            logger.warning("The saved strategies cannot be read: %s", exc, extra=_DOMAIN)
            strategies_problem = f"The saved strategies cannot be read: {exc}"
    return pages.dashboard.page(
        "data_compare.html",
        "/data",
        symbol=symbol,
        bar_size=bar_size,
        sec_type=sec_type,
        first=first,
        second=second,
        providers=providers,
        result=result,
        problem=problem,
        largest=largest,
        factor=factor,
        series_url=_series_url(one),
        signals=signals,
        strategies=strategies,
        strategies_problem=strategies_problem,
        chart=f"/data/compare/bars?{urlencode(query)}" if result is not None and result.shared else None,
    )


def _strategies_using(pages: DataPages, symbol: str) -> list[str]:
    """The saved strategies whose newest version trades or reads *symbol*. Raises ``sqlite3.Error``."""
    found = []
    for item in DefinitionStore(pages.prices.registry).newest():
        values = {"definition": dict(item.definition), "symbol": item.symbol, "schedule": item.schedule}
        draft, _problems = check_draft(values)
        if draft is not None and symbol in symbols_of(draft):
            found.append(item.name)
    return found


@router.post("/data/compare/signals")
async def data_compare_signals(
    request: Request,
    symbol: Annotated[str, Form()] = "",
    first: Annotated[str, Form()] = "",
    second: Annotated[str, Form()] = "",
    strategy: Annotated[str, Form()] = "",
) -> HTMLResponse:
    """What a strategy would have decided differently on the two providers, as ``research.py`` works it out."""
    pages = _pages(request)
    try:
        await run_in_threadpool(_pair, pages, symbol, _SIGNAL_SIZE, "STK", first, second)
        names = await run_in_threadpool(_strategies_using, pages, symbol)
    except sqlite3.Error as exc:
        logger.warning("The saved strategies cannot be read: %s", exc, extra=_DOMAIN)
        return _signals(pages, {"ok": False, "problems": [{"text": f"The saved strategies cannot be read: {exc}"}]})
    if strategy not in names:
        return _signals(pages, {"ok": False, "problems": [{"text": f"Choose a strategy that uses {symbol}."}]})
    config = pages.dashboard.settings.research_config_path
    arguments = ["signal-differences", strategy, f"--providers={first},{second}"]
    # The status code is not passed on: the page shows the words of the answer, whatever it is.
    _status, answer = await preview_routes.short_research(config, arguments, "comparison")
    return _signals(pages, answer)


def _signals(pages: DataPages, answer: Mapping[str, Any]) -> HTMLResponse:
    """The answer of ``signal-differences`` as sentences and tables, the newest day first."""
    if not answer["ok"]:
        return pages.dashboard.render("parts/data_signals.html", problems=[p["text"] for p in answer["problems"]])
    first, second = answer["providers"]
    total = f"{answer['days']:,}"
    holdings = answer["compared"] != "rules"
    rules = []
    for rule in answer["rules"]:
        rows = sorted(
            [(row, first) for row in rule["only_first"]] + [(row, second) for row in rule["only_second"]],
            key=lambda item: item[0]["day"],
            reverse=True,
        )
        count = f"{len(rows):,}" if rows else "none"
        if answer["compared"] == "holdings":
            sentence = f"On {count} of {total} days {rule['symbol']} would have been held on one provider only."
        elif answer["compared"] == "qualifying days":
            sentence = f"On {count} of {total} days {rule['symbol']} would have qualified on one provider only."
        elif rows:
            sentence = f"On {count} of {total} days {rule['rule']} would have differed."
        else:
            sentence = f"On none of {total} days would {rule['rule']} have differed."
        rules.append(
            {
                "title": rule["rule"][:1].upper() + rule["rule"][1:],
                "sentence": sentence,
                "both": f"{rule['both']:,}",
                "rows": [
                    [
                        _day(date.fromisoformat(row["day"])),
                        provider,
                        _number(row["first_close"]),
                        _number(row["second_close"]),
                    ]
                    for row, provider in rows[:_MAX_SIGNAL_DAYS]
                ],  # fmt: skip
                "count": len(rows),
            }
        )
    differing = f"{answer['differing_days']:,}" if answer["differing_days"] else "none"
    headline = None
    if answer["compared"] == "holdings":
        headline = f"On {differing} of {total} days the symbols held would have differed."
    elif holdings:
        headline = f"On {differing} of {total} days the symbols that qualify would have differed."
    return pages.dashboard.render(
        "parts/data_signals.html",
        problems=[],
        providers=(first, second),
        name=answer["name"],
        version=answer["version"],
        first_day=_day(date.fromisoformat(answer["first_day"])),
        last_day=_day(date.fromisoformat(answer["last_day"])),
        total=total,
        headline=headline,
        compared=answer["compared"],
        left_out=[(provider, count) for provider, count in answer["left_out"].items() if count],
        rules=rules,
        shown=_MAX_SIGNAL_DAYS,
    )


@router.get("/data/confirm/download")
def data_confirm_download(request: Request, symbols: str = "", start: str = "", what: str = "prices") -> Response:
    """The sentence to agree to before the Data page queues a download, with the checks of the backtest form."""
    day = start.replace("-", "")
    dashboard = _pages(request).dashboard
    if what == "rates":
        return backtest_form_routes.confirm_rates_download(dashboard, request, day, {"page": "data"})
    names = ",".join(part for part in re.split(r"[\s,;]+", symbols.upper()) if part)
    return backtest_form_routes.confirm_prices_download(dashboard, request, names, day, {"page": "data"})


@router.get("/data/compare/bars")
def data_compare_bars(
    request: Request,
    symbol: str = "",
    bar_size: str = "",
    first: str = "",
    second: str = "",
    sec_type: str = "STK",
) -> Response:
    """The difference in percent over time as JSON."""
    pages = _pages(request)
    one, two, _ = _pair(pages, symbol, bar_size, sec_type, first, second)
    daily = bar_size in DAILY_SIZES
    try:
        line = difference_points(pages.prices.read(one), pages.prices.read(two), daily)
    except PriceDataError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    note = None
    if len(line) > _MAX_BARS:
        note = f"The chart shows the newest {_MAX_BARS:,} of {len(line):,} bars."
        line = line[-_MAX_BARS:]
    return JSONResponse({"daily": daily, "line": line, "note": note})


# ── import ───────────────────────────────────────────────────────────────


@router.get("/data/import")
def import_page(request: Request) -> HTMLResponse:
    """The form for one file."""
    pages = _pages(request)
    return pages.dashboard.page(
        "data_import.html",
        "/data",
        providers=[name for name in pages.prices.providers() if name != IBKR],
        bar_sizes=sorted(VALID_BAR_SIZES, key=lambda size: (size != "1 day", size)),
        max_bytes=MAX_UPLOAD_BYTES,
    )


@router.post("/data/import")
async def import_preview(request: Request) -> Response:
    """Take the file, and show what an import of it would do. Stores no price."""
    pages = _pages(request)
    # Refused before the body is read. The server takes no more than the length that is announced.
    length = request.headers.get("content-length", "")
    if not (length.isascii() and length.isdigit()):
        return error_response(pages.dashboard, request.headers, 411, "Not imported", "The size of the file is unknown.")
    too_large = f"A file can have at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
    if int(length) > MAX_UPLOAD_BYTES + _FORM_OVERHEAD_BYTES:
        return error_response(pages.dashboard, request.headers, 413, "Not imported", too_large)
    async with request.form(max_files=1, max_fields=40) as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            return await run_in_threadpool(pages.refused, {"file": ["Choose a file."]})
        values = {name: value for name, value in form.items() if isinstance(value, str)}
        try:
            return await run_in_threadpool(pages.preview, upload.file, upload.filename, values)
        except HTTPException as exc:
            if exc.status_code != 413:  # noqa: PLR2004
                raise
            return error_response(pages.dashboard, request.headers, 413, "Not imported", too_large)


@router.post("/data/import/{upload_id}")
def import_save(request: Request, upload_id: str) -> HTMLResponse:
    """Import the previewed file."""
    return _pages(request).save(request, upload_id)


@router.get("/data/import/{upload_id}/bars")
def import_bars(request: Request, upload_id: str) -> Response:
    """The bars of a previewed file as JSON."""
    pages = _pages(request)
    record = pages.records.get(upload_id)
    if record is None or record.chart is None:
        raise HTTPException(404)
    root, provider = record.chart
    options = record.options
    series = Series(provider, options.symbol, options.sec_type, options.bar_size)
    reader = PriceData(root, pages.prices.registry, pages.prices.data, pages.prices.execution)
    try:
        bars = reader.read(series)
        accepted, _problem = reader.accepted_jumps(series.symbol)
        findings = reader.findings(series, bars, accepted)
    except PriceDataError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    jumps = [(f.day, f.text) for f in findings or [] if f.kind != "missing"]
    return _bars_json(bars, options.bar_size in DAILY_SIZES, jumps)

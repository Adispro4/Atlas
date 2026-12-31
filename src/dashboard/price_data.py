"""Read-only reading of the stored prices for the Data page.

Nothing here writes a price or a database. The series are the Parquet files of each
provider's store. ``metadata.sqlite`` adds the currency and where they came from. A
file that cannot be read gives a sentence about it, never an error page.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import threading
from bisect import bisect_left, bisect_right
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from src.core.bar_checks import BarChecker, usable_bars
from src.core.const import VALID_BAR_SIZES
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import list_providers, provider_root


if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence
    from pathlib import Path

    from src.core.config import DataConfig, ExecutionConfig
    from src.core.markets import Market


__all__: list[str] = [
    "DAILY_SIZES",
    "READ_ERRORS",
    "Finding",
    "Gap",
    "Listing",
    "PriceData",
    "PriceDataError",
    "Series",
    "SkippedRange",
    "chart_time",
    "difference_points",
    "real_bars",
    "sessions",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

DAILY_SIZES: frozenset[str] = frozenset({"1 day", "1 week", "1 month"})
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, pa.ArrowException)
"""What reading a damaged or missing price file can raise."""

_SEC_TYPES: tuple[str, ...] = ("STK", "OPT", "FUT", "CASH", "IDX")
_SESSION_TYPES: frozenset[str] = frozenset({"STK", "IDX"})
"""Security types that trade on the sessions of a stock market."""
_BAR_SIZES: dict[str, str] = {size.replace(" ", ""): size for size in VALID_BAR_SIZES}
_STAMPS = re.compile(r"_(\d{8}_\d{6})_(\d{8}_\d{6})\.parquet$")
_STAMP_FORMAT = "%Y%m%d_%H%M%S"
_PRICE_COLUMNS = ("open", "high", "low", "close")


class PriceDataError(Exception):
    """Prices that cannot be read. The message says which and why, in plain English."""


@dataclass(frozen=True)
class Series:
    """One stored series. ``bars`` leaves out placeholders, and is ``None`` if the file cannot be read."""

    provider: str
    symbol: str
    sec_type: str
    bar_size: str
    currency: str | None = None
    first: datetime | None = None
    last: datetime | None = None
    bars: int | None = None
    placeholders: int = 0
    updated: datetime | None = None
    source: str | None = None
    label: str | None = None
    filename: str | None = None
    behind: int | None = None
    """Sessions of its market between the newest daily bar and the last closed session."""
    problem: str | None = None

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.provider, self.symbol, self.bar_size, self.sec_type


@dataclass(frozen=True)
class Listing:
    """Every stored series, and what could not be read."""

    series: tuple[Series, ...]
    problems: tuple[str, ...]


@dataclass(frozen=True)
class Gap:
    """A bar that is not there."""

    time: datetime
    kind: str


@dataclass(frozen=True)
class SkippedRange:
    """A stretch that a download could not fetch."""

    start: str
    end: str
    reason: str


@dataclass(frozen=True)
class Finding:
    """Something a strategy would not trust. ``move`` is the size of a jump in percent."""

    day: date
    kind: str
    move: float | None
    text: str


@dataclass(frozen=True)
class _FileFacts:
    """What one Parquet file holds, without its placeholders."""

    bars: int
    placeholders: int
    first: datetime
    last: datetime


def chart_time(stamp: pd.Timestamp, daily: bool) -> str | int:
    """A time as Lightweight Charts takes it: a day for daily bars, else epoch seconds."""
    return stamp.date().isoformat() if daily else int(stamp.timestamp())


def real_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """The bars without placeholders and without prices that are not numbers, oldest first."""
    if "synthetic" in bars.columns:
        bars = bars[~bars["synthetic"].eq(True)]
    finite = np.isfinite(bars[list(_PRICE_COLUMNS)].astype("float64")).all(axis=1)
    bars = bars[finite].sort_index()
    return bars[~bars.index.duplicated(keep="last")]


def difference_points(one: pd.DataFrame, two: pd.DataFrame, daily: bool) -> list[dict[str, str | int | float]]:
    """How far the close of *two* is from that of *one*, in percent, on the times that both have."""
    closes = []
    for bars in (one, two):
        series = real_bars(bars)["close"].astype("float64")
        if daily:
            series.index = pd.DatetimeIndex(series.index).normalize()
        closes.append(series[~series.index.duplicated(keep="last")])
    first, second = closes
    shared = first.index.intersection(second.index)
    difference = (second.loc[shared] / first.loc[shared] - 1) * 100
    return [
        {"time": chart_time(stamp, daily), "value": round(float(value), 6)}
        for stamp, value in difference.items()
        if math.isfinite(value)
    ]


@lru_cache(maxsize=16)
def _calendar_sessions(calendar_name: str, first_year: int, last_year: int) -> tuple[list[date], list[datetime]]:
    """The days and closing times of one exchange calendar in these years."""
    try:
        import exchange_calendars  # type: ignore[import-untyped]
    except ImportError as exc:
        msg = "The exchange calendar is not installed. Run: uv sync --extra dev --extra research"
        raise PriceDataError(msg) from exc
    try:
        calendar = exchange_calendars.get_calendar(
            calendar_name, start=date(first_year, 1, 1), end=date(last_year, 12, 31)
        )
    except ValueError as exc:
        msg = f"The exchange calendar {calendar_name} has no sessions for {first_year} to {last_year}: {exc}"
        raise PriceDataError(msg) from exc
    days = [stamp.date() for stamp in calendar.sessions]
    closes = [close.to_pydatetime() for close in calendar.closes]
    return days, closes


def sessions(start: date, end: date, markets: Collection[Market]) -> list[date]:
    """The days from *start* to *end*, both included, on which at least one of *markets* was open.

    Raises ``PriceDataError``.
    """
    if start > end:
        return []
    found: set[date] = set()
    for market in markets:
        days, _ = _calendar_sessions(market.exchange_calendar, start.year, end.year)
        found.update(days[bisect_left(days, start) : bisect_right(days, end)])
    return sorted(found)


def _query(database: Path, table: str, sql: str, parameters: Sequence[object] = ()) -> list[Mapping[str, object]]:
    """The rows of *sql*, none while *table* is not there. Creates no file.

    Without a write-ahead file the database is opened as unchanging, because a
    reader of a write-ahead database would otherwise create one.
    """
    if not database.exists():
        return []
    mode = "mode=ro" if database.with_name(f"{database.name}-wal").exists() else "mode=ro&immutable=1"
    with closing(sqlite3.connect(f"{database.as_uri()}?{mode}", uri=True, timeout=1.0)) as connection:
        connection.row_factory = sqlite3.Row
        known = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,))
        if known.fetchone() is None:
            return []
        return [dict(row) for row in connection.execute(sql, tuple(parameters)).fetchall()]


def _moment(value: object) -> datetime | None:
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _may_have_placeholders(metadata: pq.FileMetaData) -> bool:
    """Whether the footer allows a bar with ``synthetic`` set."""
    names = metadata.schema.names
    if "synthetic" not in names:
        return False
    column = names.index("synthetic")
    for group in range(metadata.num_row_groups):
        statistics = metadata.row_group(group).column(column).statistics
        if statistics is None or not statistics.has_min_max or statistics.max:
            return True
    return False


class PriceData:
    """The stored prices of all providers, for reading only."""

    def __init__(self, storage_root: Path, registry: Path, data: DataConfig, execution: ExecutionConfig) -> None:
        self.storage_root = storage_root
        self.registry = registry
        self.data = data
        self.execution = execution
        """Says which market each symbol is listed in."""
        self._facts: dict[tuple[Path, int, int], _FileFacts] = {}
        self._guard = threading.Lock()

    def providers(self) -> list[str]:
        """IBKR, then every other provider with a folder."""
        try:
            return list_providers(self.storage_root)
        except OSError as exc:
            logger.warning("Cannot list the providers: %s", exc, extra=_DOMAIN)
            return ["ibkr"]

    def listing(self, now: datetime | None = None) -> Listing:
        """Every series of every provider."""
        problems: list[str] = []
        series: list[Series] = []
        for provider in self.providers():
            series.extend(self._provider_series(provider, problems))
        series = self._with_age(series, now or datetime.now(UTC), problems)
        return Listing(tuple(sorted(series, key=lambda item: item.key)), tuple(problems))

    def read(self, series: Series) -> pd.DataFrame:
        """All stored bars of *series*, placeholders included. Raises ``PriceDataError``."""
        name = f"The {series.bar_size} prices of {series.symbol} from {series.provider}"
        try:
            bars = self._store(series.provider).read(series.symbol, series.sec_type, series.bar_size)
        except READ_ERRORS as exc:
            msg = f"{name} cannot be read: {exc}"
            raise PriceDataError(msg) from exc
        if bars is None:
            msg = f"{name} have no price file."
            raise PriceDataError(msg)
        missing = sorted({*_PRICE_COLUMNS, "volume"} - set(bars.columns))
        if missing or not isinstance(bars.index, pd.DatetimeIndex) or bars.index.tz is None:
            msg = f"{name} are not stored as bars. Missing: {', '.join(missing) or 'the times'}."
            raise PriceDataError(msg)
        return bars

    def gaps(self, series: Series, bars: pd.DataFrame) -> tuple[list[Gap], list[SkippedRange], list[str]]:
        """Recorded gaps and placeholders without a price, and the ranges that a download skipped."""
        daily = series.bar_size in DAILY_SIZES
        database = provider_root(self.storage_root, series.provider) / "metadata.sqlite"
        wanted = (series.symbol, series.sec_type, series.bar_size)
        problems: list[str] = []
        recorded: list[Mapping[str, object]] = []
        skipped: list[Mapping[str, object]] = []
        try:
            recorded = _query(
                database,
                "data_gaps",
                "SELECT expected_timestamp, gap_type FROM data_gaps WHERE symbol = ? AND sec_type = ? AND bar_size = ?",
                wanted,
            )
            skipped = _query(
                database,
                "download_gaps",
                "SELECT DISTINCT expected_start, expected_end, reason FROM download_gaps "
                "WHERE symbol = ? AND sec_type = ? AND bar_size = ? ORDER BY expected_start",
                wanted,
            )
        except (sqlite3.Error, OSError) as exc:
            problems.append(f"The recorded gaps cannot be read from {database.name}: {exc}")

        def key(moment: datetime) -> object:
            return moment.date() if daily else moment

        real = {key(stamp.to_pydatetime()) for stamp in real_bars(bars).index}
        found: dict[object, Gap] = {}
        for row in recorded:
            moment = _moment(row["expected_timestamp"])
            if moment is not None and key(moment) not in real:
                kind = "Missing session" if row["gap_type"] == "missing_session" else "Missing bar"
                found[key(moment)] = Gap(moment, kind)
        if "synthetic" in bars.columns:
            for stamp in bars.index[bars["synthetic"].eq(True)]:
                at = stamp.to_pydatetime()
                if key(at) not in real:
                    found.setdefault(key(at), Gap(at, "Placeholder, no price"))
        ranges = [SkippedRange(str(r["expected_start"]), str(r["expected_end"]), str(r["reason"])) for r in skipped]
        return sorted(found.values(), key=lambda gap: gap.time, reverse=True), ranges, problems

    def accepted_jumps(self, symbol: str) -> tuple[list[date], str | None]:
        """The days of *symbol* that were marked as real, and why they cannot be read, if so."""
        try:
            rows = _query(self.registry, "accepted_jumps", "SELECT day FROM accepted_jumps WHERE symbol = ?", (symbol,))
            return sorted(date.fromisoformat(str(row["day"])) for row in rows), None
        except (sqlite3.Error, OSError, ValueError) as exc:
            return [], f"The accepted jumps cannot be read from {self.registry.name}: {exc}"

    def findings(self, series: Series, bars: pd.DataFrame, accepted: Sequence[date]) -> list[Finding] | None:
        """What the checks of live trading find, newest first. ``None`` for series that they are not made for.

        Raises ``PriceDataError``.
        """
        if series.bar_size != "1 day" or series.sec_type not in _SESSION_TYPES:
            return None
        usable = usable_bars(bars)
        if usable.empty:
            return []
        marked = frozenset((series.symbol, day) for day in accepted)
        checker = BarChecker(self.data, lambda: marked)
        stored = sessions(bars.index.min().date(), bars.index.max().date(), [self.execution.market_of(series.symbol)])
        before = usable["close"].shift(1)
        up = (usable["high"] / before - 1) * 100
        down = (usable["low"] / before - 1) * 100
        moves = {
            stamp.date(): float(max(high, low, key=abs))
            for stamp, high, low in zip(usable.index, up, down, strict=True)
        }
        return [
            Finding(found.day, found.kind, moves.get(found.day) if found.kind == "jump" else None, found.text)
            for found in reversed(checker.findings(series.symbol, bars, stored))
        ]

    def _store(self, provider: str) -> ParquetStore:
        return ParquetStore(provider_root(self.storage_root, provider))

    def _provider_series(self, provider: str, problems: list[str]) -> list[Series]:
        root = provider_root(self.storage_root, provider)
        records = self._records(root, provider, problems)
        found: dict[tuple[str, str, str], Series] = {}
        for sec_type in _SEC_TYPES:
            try:
                folders = [path for path in (root / sec_type).glob("*/*") if path.is_dir()]
            except OSError as exc:
                problems.append(f"The {sec_type} prices of {provider} cannot be listed: {exc}")
                continue
            for folder in folders:
                symbol, bar_size = folder.parent.name, _BAR_SIZES.get(folder.name)
                if bar_size is None or symbol.startswith("."):
                    continue
                item = self._file_series(provider, symbol, sec_type, bar_size)
                if item is not None:
                    found[symbol, sec_type, bar_size] = item
        for key in records.keys() - found.keys():
            symbol, sec_type, bar_size = key
            found[key] = Series(provider, symbol, sec_type, bar_size, problem="The price file is missing.")
        return [self._with_record(item, records.get(key, [])) for key, item in found.items()]

    def _records(
        self, root: Path, provider: str, problems: list[str]
    ) -> dict[tuple[str, str, str], list[Mapping[str, object]]]:
        """The rows of ``download_state``, by series."""
        try:
            rows = _query(root / "metadata.sqlite", "download_state", "SELECT * FROM download_state")
        except (sqlite3.Error, OSError) as exc:
            problems.append(f"metadata.sqlite of {provider} cannot be read: {exc}")
            return {}
        records: dict[tuple[str, str, str], list[Mapping[str, object]]] = {}
        for row in rows:
            key = (str(row.get("symbol")), str(row.get("sec_type")), str(row.get("bar_size")))
            records.setdefault(key, []).append(row)
        return records

    def _file_series(self, provider: str, symbol: str, sec_type: str, bar_size: str) -> Series | None:
        blank = Series(provider, symbol, sec_type, bar_size)
        store = self._store(provider)
        try:
            with store.locked(symbol, sec_type, bar_size):
                path = store.get_file_path(symbol, sec_type, bar_size)
                if path is None:
                    return None
                facts = self._file_facts(path)
        except READ_ERRORS as exc:
            return Series(provider, symbol, sec_type, bar_size, problem=f"The price file cannot be read: {exc}")
        if facts is None:
            try:
                facts = self._count_without_placeholders(blank)
            except PriceDataError as exc:
                return Series(provider, symbol, sec_type, bar_size, problem=str(exc))
        return Series(
            provider,
            symbol,
            sec_type,
            bar_size,
            first=facts.first,
            last=facts.last,
            bars=facts.bars,
            placeholders=facts.placeholders,
        )

    def _file_facts(self, path: Path) -> _FileFacts | None:
        """From the footer and the name. ``None`` if only the bars can say, because of placeholders."""
        status = path.stat()
        cache_key = (path, status.st_mtime_ns, status.st_size)
        with self._guard:
            known = self._facts.get(cache_key)
        if known is not None:
            return known
        metadata = pq.read_metadata(path)
        stamps = _STAMPS.search(path.name)
        if stamps is None or _may_have_placeholders(metadata):
            return None
        first, last = (datetime.strptime(text, _STAMP_FORMAT).replace(tzinfo=UTC) for text in stamps.groups())
        facts = _FileFacts(metadata.num_rows, 0, first, last)
        with self._guard:
            self._facts[cache_key] = facts
        return facts

    def _count_without_placeholders(self, series: Series) -> _FileFacts:
        """Read the bars, once for each version of the file."""
        path = self._store(series.provider).get_file_path(series.symbol, series.sec_type, series.bar_size)
        bars = self.read(series)
        real = real_bars(bars)
        if path is None or real.empty:
            msg = "The price file holds no prices."
            raise PriceDataError(msg)
        facts = _FileFacts(
            len(real),
            int(bars["synthetic"].eq(True).sum()) if "synthetic" in bars.columns else 0,
            real.index[0].to_pydatetime(),
            real.index[-1].to_pydatetime(),
        )
        try:
            status = path.stat()
        except OSError:
            return facts
        with self._guard:
            self._facts[path, status.st_mtime_ns, status.st_size] = facts
        return facts

    @staticmethod
    def _with_record(item: Series, rows: list[Mapping[str, object]]) -> Series:
        if not rows:
            return item
        newest = max(rows, key=lambda row: str(row.get("updated_at")))
        currencies = sorted({str(row["currency"]) for row in rows if row.get("currency")})
        return replace(
            item,
            currency=", ".join(currencies) or None,
            updated=_moment(newest.get("updated_at")),
            source=_text(newest.get("source")),
            label=_text(newest.get("import_source_label")),
            filename=_text(newest.get("import_filename")),
        )

    def _with_age(self, series: list[Series], now: datetime, problems: list[str]) -> list[Series]:
        """Each daily series with the number of closed sessions of its market after its newest bar."""
        dated: dict[str, list[Series]] = {}
        markets: dict[str, Market] = {}
        for item in series:
            if item.bar_size == "1 day" and item.sec_type in _SESSION_TYPES and item.last is not None:
                market = self.execution.market_of(item.symbol)
                markets[market.name] = market
                dated.setdefault(market.name, []).append(item)
        ages: dict[tuple[str, str, str, str], int] = {}
        for name, items in dated.items():
            oldest = min(item.last.date() for item in items if item.last is not None)
            try:
                days, closes = _calendar_sessions(
                    markets[name].exchange_calendar, min(oldest.year, now.year - 1), now.year
                )
            except PriceDataError as exc:
                problems.append(str(exc))
                continue
            closed = bisect_right(closes, now)
            ages |= {
                item.key: max(0, closed - bisect_right(days, item.last.date()))
                for item in items
                if item.last is not None
            }
        return [replace(item, behind=ages.get(item.key)) for item in series]

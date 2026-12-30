"""Checks and conversions of an imported price file.

Each one stops with ``ImportRefusedError`` where it would otherwise have to guess
about prices or dates. The message says what to do.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


__all__: list[str] = [
    "DAILY_BAR_SIZES",
    "ImportRefusedError",
    "Split",
    "apply_date_order",
    "apply_splits",
    "check_unit",
    "daily_index",
    "parse_split",
    "read_currency",
    "read_numbers",
    "read_splits_file",
    "scale_billionths",
    "select_symbol",
    "zone_of",
]

type Split = tuple[date, float]
type DateOrder = Literal["dmy", "mdy"]

DAILY_BAR_SIZES: frozenset[str] = frozenset({"1 day", "1 week", "1 month"})
PRICES: tuple[str, ...] = ("open", "high", "low", "close")

_NAME_COLUMNS = ("symbol", "ticker", "instrument", "raw_symbol")
_ID_COLUMNS = ("instrument_id",)
_DAY_MONTH_DATE = re.compile(r"\s*(\d{1,2})[/.\- ](\d{1,2})[/.\- ](\d{2}|\d{4})(?!\d)(.*)", re.DOTALL)
_COMPACT_DATES = (19_000_101, 21_001_231)
_LEAST_EPOCH_SECONDS = 100_000_000
_MOST_EPOCH_SECONDS = 100_000_000_000
_BILLIONTHS_MEDIAN = 10_000_000
_UNDEFINED_PRICE = np.iinfo(np.int64).max
"""Databento's raw files write this where they have no price."""
_MOST_SCALE = 20.0
_LISTED = 10


class ImportRefusedError(ValueError):
    """Why a file cannot be imported as it is."""


def listed(items: Sequence[str], limit: int = 5) -> str:
    more = f" (and {len(items) - limit} more)" if len(items) > limit else ""
    return "; ".join(items[:limit]) + more


def select_symbol(df: pd.DataFrame, chosen: str | None, target: str) -> tuple[pd.DataFrame, list[str]]:
    """The rows of one symbol, and warnings. Instrument IDs count only without a column of names."""
    by_name = {str(column).lower(): column for column in df.columns}
    columns = [by_name[name] for name in _NAME_COLUMNS if name in by_name] or [
        by_name[name] for name in _ID_COLUMNS if name in by_name
    ]
    if not columns:
        if chosen is not None:
            msg = f"--file-symbol {chosen} was given, but the file has no column that names a symbol"
            raise ImportRefusedError(msg)
        return df, []

    values = {column: df[column].astype("string").str.strip().fillna("") for column in columns}
    if chosen is not None:
        for column in columns:
            if (values[column] == chosen).any():
                if (values[column] == "").any():
                    msg = f"{int((values[column] == '').sum())} rows have no symbol in column {column!r}"
                    raise ImportRefusedError(msg)
                return df[values[column] == chosen], []
        found = sorted(set(values[columns[0]]))
        msg = f"the file has no symbol {chosen!r}. It holds {len(found)}: {', '.join(found[:_LISTED])}"
        raise ImportRefusedError(msg)

    for column in columns:
        found = sorted(set(values[column]))
        if len(found) > 1:
            names = ", ".join(name or "(empty)" for name in found[:_LISTED])
            msg = f"the file holds {len(found)} symbols: {names}. Choose one with --file-symbol"
            raise ImportRefusedError(msg)
    only = values[columns[0]].iloc[0] if len(df) else ""
    if columns[0] != by_name.get("instrument_id") and only and only.upper() != target.upper():
        return df, [f"the file names the symbol {only!r}, and it is stored as {target!r}"]
    return df, []


def read_currency(df: pd.DataFrame, given: str | None) -> str:
    """The price currency from the file's column or the option. There is no default."""
    column = next((name for name in df.columns if str(name).lower() == "currency"), None)
    if column is None:
        if given is None:
            msg = "the currency of the prices is not known. Give it with --currency, such as --currency USD"
            raise ImportRefusedError(msg)
        return given
    found = sorted({str(value).strip() for value in df[column].fillna("")})
    if len(found) != 1:
        msg = f"the file holds prices in several currencies: {', '.join(found)}"
        raise ImportRefusedError(msg)
    currency = found[0]
    if currency in {"GBX", "GBp"} or not re.fullmatch(r"[A-Z]{3}", currency):
        msg = f"the file's currency is {currency!r}. Convert the prices to a currency such as GBP first"
        raise ImportRefusedError(msg)
    if given is not None and given != currency:
        msg = f"the file's currency is {currency}, but --currency says {given}"
        raise ImportRefusedError(msg)
    return currency


def read_numbers(df: pd.DataFrame, columns: Sequence[str], delimiter: str) -> tuple[pd.DataFrame, bool]:
    """Turn decimal commas into points, only where a value proves that the comma marks decimals."""
    if delimiter == ",":
        return df, False
    text = [name for name in columns if not pd.api.types.is_numeric_dtype(df[name])]
    values = [str(value).strip() for name in text for value in df[name].dropna()]
    with_comma = [value for value in values if "," in value]
    proven = any(not re.fullmatch(r"-?[\d.]+,\d{3}", value) for value in with_comma)
    # A point may only group thousands, or removing it would change the number.
    marked = [value for value in values if "," in value or "." in value]
    if not proven or any(not re.fullmatch(r"-?(\d{1,3}(\.\d{3})+|\d+)(,\d+)?", value) for value in marked):
        return df, False
    df = df.copy()
    for name in text:
        df[name] = df[name].astype("string").str.strip().str.replace(".", "", regex=False).str.replace(",", ".")
    return df, True


def scale_billionths(df: pd.DataFrame, preset: str) -> tuple[pd.DataFrame, bool]:
    """Turn Databento's raw prices into prices. *df* holds numbers already.

    Raises ``ImportRefusedError`` for such prices from any other source.
    """
    prices = df[list(PRICES)]
    finite = prices.to_numpy()[np.isfinite(prices.to_numpy())]
    if not finite.size or not (finite == np.round(finite)).all():
        return df, False
    if float(df["close"].median()) <= _BILLIONTHS_MEDIAN:
        return df, False
    if preset != "databento":
        msg = (
            f"the prices are whole numbers around {df['close'].median():.0f}. Databento's raw files count in "
            "billionths: use --preset databento for them, or convert the prices to their currency"
        )
        raise ImportRefusedError(msg)
    df = df.copy()
    for name in PRICES:
        df[name] = df[name].where(df[name] < float(_UNDEFINED_PRICE)) / 1e9
    return df, True


def check_unit(df: pd.DataFrame, reference: pd.DataFrame, daily: bool) -> None:
    """Stop if the prices are far from IBKR's over the days that both have."""
    theirs = reference["close"].astype("float64")
    ours = df["close"]
    if daily:
        theirs.index = pd.DatetimeIndex(theirs.index).normalize()
    common = ours.index.intersection(theirs.index)
    if not len(common):
        return
    factor = float((ours.loc[common] / theirs.loc[common]).median())
    if not math.isfinite(factor) or 1 / _MOST_SCALE <= factor <= _MOST_SCALE:
        return
    size, direction = (factor, "times") if factor > 1 else (1 / factor, "times smaller than")
    round_size = 100 if 80 <= size <= 125 else round(size)  # noqa: PLR2004
    hint = " (pence against pounds, or cents against dollars)" if round_size == 100 else ""  # noqa: PLR2004
    msg = (
        f"the prices are about {round_size} {direction} IBKR's stored prices over {len(common)} shared bars: "
        f"they differ by a factor of {round_size}{hint}. Convert them, or enter the splits that are missing"
    )
    raise ImportRefusedError(msg)


# ── Dates ────────────────────────────────────────────────────────────────


def apply_date_order(column: pd.Series, order: DateOrder | None) -> pd.Series:
    """Rewrite dates such as 01/02/2024 as 2024-02-01 or 2024-01-02. Other columns are returned as they are.

    Raises ``ImportRefusedError`` if both readings are possible and *order* does not say which.
    """
    if pd.api.types.is_numeric_dtype(column) or pd.api.types.is_datetime64_any_dtype(column):
        return column
    matches = [_DAY_MONTH_DATE.fullmatch(value) if isinstance(value, str) else None for value in column]
    found = [match for match in matches if match]
    if not found:
        return column
    if any(len(match[3]) == 2 for match in found):  # noqa: PLR2004
        msg = "the file writes years with two digits. Write them with four"
        raise ImportRefusedError(msg)
    others = [
        f"line {index + 2}: {value!r}"
        for index, value, match in zip(column.index, column, matches, strict=True)
        if not match and not pd.isna(value)
    ]
    if others:
        msg = f"{len(others)} dates are not written like the others: {listed(others)}"
        raise ImportRefusedError(msg)
    month_first = all(int(match[1]) <= 12 for match in found)  # noqa: PLR2004
    day_first = all(int(match[2]) <= 12 for match in found)  # noqa: PLR2004
    differ = any(int(match[1]) != int(match[2]) for match in found)
    if (order == "mdy" and not month_first) or (order == "dmy" and not day_first):
        msg = f"the dates of the file cannot be read as --date-order {order}"
        raise ImportRefusedError(msg)
    if order is None:
        if not month_first and not day_first:
            msg = "some dates of the file read only as day/month and others only as month/day"
            raise ImportRefusedError(msg)
        if month_first and day_first and differ:
            sample = found[0].string.strip()
            msg = f"dates such as {sample!r} can be day/month or month/day. Say which with --date-order dmy or mdy"
            raise ImportRefusedError(msg)
        order = "mdy" if month_first else "dmy"
    month, day = (1, 2) if order == "mdy" else (2, 1)
    return pd.Series(
        [
            f"{match[3]}-{int(match[month]):02d}-{int(match[day]):02d}{match[4]}" if match else value
            for value, match in zip(column, matches, strict=True)
        ],
        index=column.index,
        dtype=object,
    )


def read_stamp_numbers(column: pd.Series, preset: str) -> pd.Series:
    """A numeric time column as times: 20240115, seconds since 1970, or nanoseconds from Databento."""
    values = column.dropna()
    low, high = float(values.min()), float(values.max())
    if _COMPACT_DATES[0] <= low and high <= _COMPACT_DATES[1] and bool((values == values.round()).all()):
        return pd.to_datetime(column.astype("Int64").astype("string"), format="%Y%m%d", errors="coerce")
    if preset == "databento" and low >= _MOST_EPOCH_SECONDS * 1_000_000:
        return pd.to_datetime(column, unit="ns", utc=True)
    if low >= _LEAST_EPOCH_SECONDS and high < _MOST_EPOCH_SECONDS:
        return pd.to_datetime(column, unit="s", utc=True)
    msg = f"the time column holds numbers from {low:.0f} to {high:.0f}, which are not dates this import can read"
    raise ImportRefusedError(msg)


def zone_of(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        msg = f"Invalid timezone: '{name}'"
        raise ImportRefusedError(msg) from None


def daily_index(
    column: pd.Series, preset: str, timezone: str | None, official_daily: bool
) -> tuple[pd.DatetimeIndex, str]:
    """Each bar at UTC midnight of its trading day, as IBKR's daily bars are stored. Also says how it was read."""
    stamps = _each_stamp(column, preset)
    zone = zone_of(timezone) if timezone is not None else None
    if preset == "databento":
        days, read_as = _databento_days(stamps, zone, official_daily)
    else:
        days, read_as = _written_days(stamps, zone)
    midnights = [datetime(day.year, day.month, day.day, tzinfo=UTC) for day in days]
    return pd.DatetimeIndex(midnights, name="timestamp").as_unit("ns"), read_as


def _each_stamp(column: pd.Series, preset: str) -> list[pd.Timestamp]:
    """Each time with its own offset. Raises ``ImportRefusedError`` with the lines that cannot be read."""
    if pd.api.types.is_numeric_dtype(column):
        column = read_stamp_numbers(column, preset)
    stamps: list[pd.Timestamp] = []
    unreadable: list[str] = []
    for index, value in column.items():
        try:
            stamp = pd.Timestamp(value.strip() if isinstance(value, str) else value)
        except (ValueError, TypeError, OverflowError):
            stamp = pd.NaT
        if pd.isna(stamp):
            unreadable.append(f"line {index + 2}: {value!r}")
        stamps.append(stamp)
    if unreadable:
        msg = f"{len(unreadable)} unparseable timestamps: {listed(unreadable)}"
        raise ImportRefusedError(msg)
    if len({stamp.tzinfo is not None for stamp in stamps}) > 1:
        msg = "Mixed timezone-aware and timezone-naive timestamps not supported"
        raise ImportRefusedError(msg)
    return stamps


def _databento_days(
    stamps: Sequence[pd.Timestamp], zone: ZoneInfo | None, official_daily: bool
) -> tuple[list[date], str]:
    utc = [stamp.tz_convert("UTC") if stamp.tzinfo else stamp.tz_localize("UTC") for stamp in stamps]
    if not all(stamp == stamp.normalize() for stamp in utc):
        exchange = zone or ZoneInfo("America/New_York")
        days = [stamp.tz_convert(exchange).date() for stamp in utc]
        return days, f"trading days, the date of each timestamp in {exchange.key}"
    if not official_daily:
        msg = (
            "these daily bars are cut at midnight UTC, so they include trading outside the exchange's "
            "session (Databento's ohlcv-1d). If they are the exchange's official daily bars, "
            "such as ohlcv-eod, give --official-daily"
        )
        raise ImportRefusedError(msg)
    return [stamp.date() for stamp in utc], "trading days, from official daily bars stamped at midnight UTC"


def _written_days(stamps: Sequence[pd.Timestamp], zone: ZoneInfo | None) -> tuple[list[date], str]:
    if all(stamp.time() == datetime.min.time() for stamp in stamps):
        return [stamp.date() for stamp in stamps], "trading days, as the file dates them"
    local = [stamp.tz_convert(zone) for stamp in stamps] if zone is not None and stamps[0].tzinfo else []
    if not local or any(stamp.time() != datetime.min.time() for stamp in local):
        msg = (
            "daily bars must be dated by trading day, but the file's timestamps have times of day. "
            "Write each bar with its trading day as the date"
        )
        raise ImportRefusedError(msg)
    return [stamp.date() for stamp in local], f"trading days, midnight in {zone}"


# ── Splits ───────────────────────────────────────────────────────────────


def parse_split(text: str) -> Split:
    """``2024-06-10:10`` is ten new shares for one old from that day. Raises ``ImportRefusedError``."""
    day, _, ratio = text.partition(":")
    try:
        split = (date.fromisoformat(day.strip()), float(ratio))
    except ValueError:
        split = None
    if split is None or not math.isfinite(split[1]) or split[1] <= 0:
        msg = f"{text!r} is not a split as YYYY-MM-DD:RATIO, such as 2024-06-10:10"
        raise ImportRefusedError(msg)
    return split


def read_splits_file(path: Path) -> list[Split]:
    """The splits of a CSV file with the columns date and ratio. Raises ``ImportRefusedError`` or ``OSError``."""
    try:
        table = pd.read_csv(path, dtype=str, encoding="utf-8-sig", skipinitialspace=True)
    except (pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError) as exc:
        msg = f"the splits file {path} cannot be read: {exc}"
        raise ImportRefusedError(msg) from exc
    table.columns = [str(name).strip().lower() for name in table.columns]
    if not {"date", "ratio"} <= set(table.columns):
        msg = f"the splits file {path} needs the columns date and ratio"
        raise ImportRefusedError(msg)
    return [parse_split(f"{row.date}:{row.ratio}") for row in table.itertuples()]


def apply_splits(df: pd.DataFrame, splits: Sequence[Split], days: Sequence[date]) -> pd.DataFrame:
    """Divide the prices before each split by its ratio and multiply the volume.

    *days* is the trading day of each bar of *df*. Raises ``ImportRefusedError``
    for a split outside them, or given twice.
    """
    dates = [day for day, _ in splits]
    if len(set(dates)) != len(dates):
        msg = "a split is given twice"
        raise ImportRefusedError(msg)
    first, last = min(days), max(days)
    df = df.copy()
    for day, ratio in splits:
        if not first < day <= last:
            msg = f"the split of {day} is outside the file, which holds {first} to {last}"
            raise ImportRefusedError(msg)
        before = np.array([bar < day for bar in days])
        df.loc[before, list(PRICES)] = df.loc[before, list(PRICES)] / ratio
        df.loc[before, "volume"] = df.loc[before, "volume"] * ratio
    return df

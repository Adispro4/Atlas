"""``research.py ingest`` and ``research.py compare-providers``."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from src.cli.research.data_commands import equity_spec
from src.cli.shared import _DOMAIN
from src.data.historical import import_checks as checks
from src.data.historical.compare_providers import Comparison, compare
from src.data.historical.importing import import_file, inspect_file
from src.data.historical.ingest import IngestConfig, IngestResult


if TYPE_CHECKING:
    from src.core.config import SystemConfig
    from src.data.historical.import_preview import ImportPreview


__all__: list[str] = ["add_compare_arguments", "add_ingest_arguments"]

logger = logging.getLogger(__name__)

_DAYS_SHOWN = 5


def add_ingest_arguments(parser: argparse.ArgumentParser) -> None:
    add = parser.add_argument
    add("--file", required=True, help="CSV, TSV, Excel or Parquet file")
    add("--symbol", required=True, help="Symbol to store the bars as")
    add("--bar-size", required=True, help="Bar size, such as '1 day' or '5 mins'")
    add("--provider", default=None, help="Where the prices come from, such as yahoo (small letters, digits, _)")
    add("--preset", default="auto", choices=["auto", "databento"], help="Layout of the file")
    add("--currency", default=None, help="Currency of the prices (default: a column of the file, or the listing)")
    add("--sec-type", default="STK", help="Security type (default: STK)")
    add("--exchange", default=None, help="Exchange (default: that of the listing, else SMART)")
    add("--timezone", default=None, help="IANA time zone of times without an offset")
    add("--delimiter", default=None, help="Single character or 'auto'")
    add("--file-symbol", default=None, help="The symbol to take from a file that holds several")
    add("--date-order", default=None, choices=["dmy", "mdy"], help="How to read dates such as 01/02/2024")
    add("--split", action="append", default=None, help="YYYY-MM-DD:RATIO, ratio new shares for one old. Repeatable")
    add("--splits", default=None, help="CSV file of splits with the columns date and ratio")
    add("--official-daily", action="store_true", help="Databento: the daily bars are the exchange's official ones")
    add("--preview", action="store_true", help="Show what would be imported, and write nothing")
    add("--json", action="store_true", help="Answer with one JSON object")
    add("--timestamp-col", default=None, help="Column name of the time")
    add("--open-col", default=None, help="Column name of the open")
    add("--high-col", default=None, help="Column name of the high")
    add("--low-col", default=None, help="Column name of the low")
    add("--close-col", default=None, help="Column name of the close")
    add("--volume-col", default=None, help="Column name of the volume")
    add("--merge", action="store_true", help="Add to stored bars of other days")
    add("--overwrite", action="store_true", help="Replace the stored bars")
    add("--skip-normalize", action="store_true", help="Skip the gap check after the import")
    add("--config", default=argparse.SUPPRESS, help="Path to config.yaml")


def add_compare_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--symbol", required=True, help="Symbol")
    parser.add_argument("--with", dest="other", required=True, help="Provider to compare")
    parser.add_argument("--against", default="ibkr", help="Provider to compare it with (default: ibkr)")
    parser.add_argument("--bar-size", default="1 day", help="Bar size (default: '1 day')")
    parser.add_argument("--sec-type", default="STK", help="Security type (default: STK)")
    parser.add_argument("--json", action="store_true", help="Answer with one JSON object")
    parser.add_argument("--config", default=argparse.SUPPRESS, help="Path to config.yaml")


def _emit(values: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(values, default=str) + "\n")


def _say(lines: list[str]) -> None:
    sys.stdout.write("\n".join(lines) + "\n")


def _refused(args: argparse.Namespace, message: str) -> int:
    logger.error("%s", message, extra=_DOMAIN)
    if args.json:
        _emit({"ok": False, "problems": [message]})
    else:
        _say([f"Not done: {message}"])
    return 1


def _options(args: argparse.Namespace, config: SystemConfig) -> IngestConfig:
    """Raises ``ValueError`` or ``OSError``."""
    file_path = Path(args.file).resolve()
    if not file_path.exists():
        msg = f"File not found: {file_path}"
        raise ValueError(msg)
    if not file_path.is_file():
        msg = f"Not a file: {file_path}"
        raise ValueError(msg)
    if args.merge and args.overwrite:
        msg = "--merge and --overwrite are mutually exclusive"
        raise ValueError(msg)
    splits = [checks.parse_split(text) for text in args.split or []]
    if args.splits is not None:
        splits += checks.read_splits_file(Path(args.splits))
    overlap: Literal["reject", "merge", "overwrite"] = "reject"
    if args.merge or args.overwrite:
        overlap = "merge" if args.merge else "overwrite"
    names = (
        "symbol", "bar_size", "provider", "preset", "currency", "sec_type", "exchange", "timezone", "delimiter",
        "file_symbol", "date_order", "official_daily", "skip_normalize", "timestamp_col", "open_col", "high_col",
        "low_col", "close_col", "volume_col",
    )  # fmt: skip
    values = {name: getattr(args, name) for name in names}
    values["exchange"] = values["exchange"] or "SMART"
    if args.symbol in config.execution.listings:
        listed = equity_spec(config, args.symbol, args.exchange, args.currency)
        values |= {"exchange": listed.exchange, "currency": listed.currency}
    return IngestConfig(file_path=file_path, overlap_policy=overlap, splits=tuple(splits), **values)


def _cmd_ingest(args: argparse.Namespace, config: SystemConfig) -> int:
    """Import a price file, or with ``--preview`` only say what it holds. Exit code 1 if it cannot be imported."""
    try:
        options = _options(args, config)
    except ValidationError as exc:
        return _refused(args, f"Invalid ingest configuration: {exc}")
    except (ValueError, OSError) as exc:
        return _refused(args, str(exc))

    storage_root = Path(config.storage.historical_data_path).resolve()
    start = time.perf_counter()
    try:
        if args.preview:
            preview = inspect_file(options, storage_root, config.data)
            if args.json:
                _emit({"ok": not preview.problems, **asdict(preview)})
            else:
                _say(_describe(preview))
            return 1 if preview.problems else 0
        result = import_file(options, storage_root, config.data)
    except (OSError, sqlite3.Error) as exc:
        return _refused(args, f"The import failed: {exc}")

    if args.json:
        _emit(_result_values(result))
    else:
        lines = _describe(result.preview) if result.preview else []
        if result.success:
            lines.append(f"Imported {result.rows_imported} bars into {result.parquet_path}")
        else:
            lines.append(f"Nothing was imported: {result.error_message}")
        _say(lines)
    if not result.success:
        logger.error("Ingest failed for %s/%s: %s", args.symbol, args.bar_size, result.error_message, extra=_DOMAIN)
        return 1
    normalized = result.normalization_result
    logger.info(
        "Ingest complete: symbol=%s, bar_size=%s, rows_imported=%d, rows_rejected=%d, "
        "path=%s, normalization=%s, elapsed=%.1fs",
        args.symbol,
        args.bar_size,
        result.rows_imported,
        result.rows_rejected,
        result.parquet_path,
        "skipped"
        if normalized is None
        else f"gaps={normalized.gaps_detected}, placeholders={normalized.placeholders_inserted}",
        time.perf_counter() - start,
        extra=_DOMAIN,
    )
    return 0


def _result_values(result: IngestResult) -> dict[str, Any]:
    return {
        "ok": result.success,
        "rows_imported": result.rows_imported,
        "path": None if result.parquet_path is None else str(result.parquet_path),
        "error": result.error_message,
        "warnings": result.warnings,
        "preview": None if result.preview is None else asdict(result.preview),
    }


def _describe(preview: ImportPreview) -> list[str]:
    lines = [
        f"{preview.symbol}, {preview.bar_size}, provider {preview.provider}, prices in {preview.currency}",
        f"{preview.bars} bars from {preview.first} to {preview.last}",
    ]
    if preview.time_zone:
        lines.append(f"Dates: {preview.time_zone}")
    if preview.columns:
        lines.append("Columns: " + ", ".join(f"{field} = {column}" for field, column in preview.columns.items()))
    rows = preview.first_bars + [row for row in preview.last_bars if row not in preview.first_bars]
    lines += [
        f"  {row['time']}  open {row['open']:g}  high {row['high']:g}  low {row['low']:g}  "
        f"close {row['close']:g}  volume {row['volume']:g}"
        for row in rows
    ]
    lines += [f"Adjusted: {text}" for text in preview.adjustments]
    if preview.overlap:
        lines.append(
            f"Already stored: {preview.overlap['stored_bars']} bars from {preview.overlap['stored_first']} to "
            f"{preview.overlap['stored_last']}, {preview.overlap['shared_bars']} of them also in the file"
        )
    lines += [f"Check: {text}" for text in preview.findings]
    lines += [f"Warning: {text}" for text in preview.warnings]
    lines += [f"Problem: {text}" for text in preview.problems]
    return lines


def _cmd_compare_providers(args: argparse.Namespace, config: SystemConfig) -> int:
    """Show how two providers' stored prices differ. Exit code 1 if they cannot be compared."""
    storage_root = Path(config.storage.historical_data_path).resolve()
    try:
        result = compare(storage_root, args.symbol, args.against, args.other, args.bar_size, args.sec_type)
    except (ValueError, OSError) as exc:
        return _refused(args, str(exc))
    if args.json:
        _emit({"ok": True, **asdict(result)})
    else:
        _say(_describe_comparison(result))
    return 0


def _describe_comparison(result: Comparison) -> list[str]:
    lines = [f"{result.symbol}, {result.bar_size}: {result.second} compared with {result.first}"]
    for name, days in ((result.first, result.only_first), (result.second, result.only_second)):
        more = ", ..." if len(days) > _DAYS_SHOWN else ""
        lines.append(f"Only in {name}: {len(days)} bars {', '.join(days[:_DAYS_SHOWN])}{more}".rstrip())
    lines.append(f"In both: {result.shared} bars")
    if result.median_difference is not None:
        lines.append(
            f"Difference of the close: median {result.median_difference:.4%}, largest {result.largest_difference:.4%}"
        )
        lines += [
            f"  {row['day']}  {result.first} {row['first']:g}  {result.second} {row['second']:g}  "
            f"{row['difference']:+.4%}"
            for row in result.largest_days
        ]
    if result.factor is not None:
        lines.append(
            f"From {result.factor_from} to {result.factor_to}, {result.second} is {result.factor:g} times "
            f"{result.first}. A split that one of them lacks, or another unit, would look like this."
        )
    return lines

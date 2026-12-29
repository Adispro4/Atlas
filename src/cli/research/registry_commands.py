"""Registry and execution report CLI commands — set-timing, execution-report.

Extracted from commands.py during C-24 (CLI decomposition).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.cli.shared import (
    _DOMAIN,
    _fmt_float,
)
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    import argparse

    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)


def _print_execution_summary(rows: list[tuple[object, ...]]) -> None:
    """Print aggregate execution summary statistics to stdout.

    Parameters
    ----------
    rows:
        Result rows from the rebalance_cycles query.  Column order:
        rebalance_id(0), strategy_name(1), strategy_type(2), timestamp(3),
        submitted_orders_json(4), actual_fills_json(5), theoretical_pnl(6),
        actual_pnl(7), slippage_bps(8), status(9).
    """
    import json

    total_cycles = len(rows)
    status_counts: dict[str, int] = {}
    total_theo_pnl = 0.0
    total_actual_pnl = 0.0
    slippage_values: list[float] = []
    unfinalized = 0

    for row in rows:
        status = str(row[9]) if row[9] is not None else "unknown"
        status_counts[status] = status_counts.get(status, 0) + 1

        if row[6] is not None:
            total_theo_pnl += float(row[6])
        else:
            unfinalized += 1

        if row[7] is not None:
            total_actual_pnl += float(row[7])

        if row[8] is not None:
            slippage_values.append(float(row[8]))

    mean_slippage = sum(slippage_values) / len(slippage_values) if slippage_values else 0.0
    sorted_slippage = sorted(slippage_values)
    if sorted_slippage:
        mid = len(sorted_slippage) // 2
        if len(sorted_slippage) % 2 == 0:
            median_slippage = (sorted_slippage[mid - 1] + sorted_slippage[mid]) / 2.0
        else:
            median_slippage = sorted_slippage[mid]
    else:
        median_slippage = 0.0

    complete_count = status_counts.get("complete", 0)
    partial_count = status_counts.get("partial", 0)
    aborted_count = status_counts.get("aborted", 0)
    denom = complete_count + partial_count + aborted_count
    fill_rate = complete_count / denom if denom > 0 else 0.0

    # Count total orders and fills across all rows
    total_orders = 0
    total_fills = 0
    for row in rows:
        try:
            orders = json.loads(row[4]) if row[4] else []  # type: ignore[arg-type]
            total_orders += len(orders)
        except (json.JSONDecodeError, TypeError):
            pass
        try:
            fills = json.loads(row[5]) if row[5] else []  # type: ignore[arg-type]
            total_fills += len(fills)
        except (json.JSONDecodeError, TypeError):
            pass

    print(f"\n{'=' * 60}")
    print("Execution Report Summary")
    print(f"{'=' * 60}")
    print(f"  Total cycles:        {total_cycles}")
    for status_name in sorted(status_counts.keys()):
        print(f"    {status_name:<20} {status_counts[status_name]}")
    print(f"  Total orders:        {total_orders}")
    print(f"  Total fills:         {total_fills}")
    print(f"  Fill rate:           {fill_rate:.2%}")
    print(f"  Theoretical PnL:     {total_theo_pnl:+.2f}")
    print(f"  Actual PnL:          {total_actual_pnl:+.2f}")
    print(f"  Mean slippage (bps): {mean_slippage:.4f}")
    print(f"  Median slippage:     {median_slippage:.4f}")
    print(f"  Unfinalized cycles:  {unfinalized}")
    print(f"{'=' * 60}\n")


def _finalize_execution_report(
    args: argparse.Namespace,
    config: SystemConfig,
    db_path: Path,
) -> int:
    """Finalize pending execution cycles with EOD close prices.

    Attempts to fetch close prices from TWS via ``ResearchClient``.
    Falls back to ``ParquetStore`` for individual symbols on error.
    Sets ``price_source='parquet_stale'`` and ``first_stale_at`` when
    ParquetStore data is stale relative to the finalize date.

    Parameters
    ----------
    args:
        CLI arguments (must include ``date`` in YYYYMMDD format).
    config:
        Validated system configuration.
    db_path:
        Path to the live_state.sqlite database.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for validation error.
    """
    import json
    import sqlite3
    import time

    # Architectural exception: finalize mode imports TheoreticalPerformanceMonitor
    # from the execution package to call finalize_cycle_pnl(). This is documented
    # in the Feature 8.4 design as a CLI-to-execution boundary crossing.
    from src.core.errors import IBKRError
    from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor

    date_str: str | None = args.date
    if date_str is None:
        logger.error("--date is required with --finalize (YYYYMMDD)", extra=_DOMAIN)
        return 1

    if not re.match(r"^\d{8}$", date_str):
        logger.error("Invalid --date format: %s (expected YYYYMMDD)", date_str, extra=_DOMAIN)
        return 1

    today_str = datetime.now(tz=UTC).strftime("%Y%m%d")
    if date_str > today_str:
        logger.error("--date %s is in the future", date_str, extra=_DOMAIN)
        return 1

    date_iso = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"

    # Auto-detect symbols from strategy_positions and pending/partial cycles
    symbols: set[str] = set()
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA query_only = ON")
    try:
        # Active position symbols
        pos_rows = conn.execute(
            "SELECT DISTINCT symbol FROM strategy_positions WHERE ABS(quantity) != 0",
        ).fetchall()
        for (sym,) in pos_rows:
            symbols.add(sym)

        # Symbols from pending/partial cycle orders
        cycle_rows = conn.execute(
            "SELECT submitted_orders_json FROM rebalance_cycles "
            "WHERE status IN ('pending', 'partial') AND timestamp LIKE ?",
            (date_iso + "%",),
        ).fetchall()
        for (orders_json,) in cycle_rows:
            if orders_json:
                try:
                    orders = json.loads(orders_json)
                    for order in orders:
                        if isinstance(order, dict) and order.get("parent_id") is None:
                            sym = order.get("symbol")
                            if sym:
                                symbols.add(sym)
                except (json.JSONDecodeError, TypeError):
                    pass
    finally:
        conn.close()

    if not symbols:
        logger.info("No symbols found for finalization on %s", date_str, extra=_DOMAIN)
        return 0

    # Attempt TWS connection for close prices
    close_prices: dict[str, float] = {}
    price_source = "tws"
    stale_symbols: set[str] = set()
    use_tws = False
    client: object | None = None

    try:
        from src.data.research_client import ResearchClient

        dispenser = RequestIdDispenser(
            initial_id=900_000,
            db_path=None,
        )
        client = ResearchClient(config.ibkr, dispenser)
        client.connect()  # type: ignore[union-attr]
        use_tws = True
    except (IBKRConnectionError, IBKRError, OSError):
        logger.info(
            "TWS connection unavailable — falling back to ParquetStore for all symbols",
            extra=_DOMAIN,
        )
        use_tws = False

    store = ParquetStore(Path(config.storage.historical_data_path).resolve())

    try:
        for sym in sorted(symbols):
            if use_tws:
                try:
                    from ibapi.contract import Contract  # type: ignore[import-untyped]

                    contract = Contract()
                    contract.symbol = sym
                    contract.secType = "STK"
                    contract.exchange = "SMART"
                    contract.currency = "USD"
                    bars = client.fetch_historical_data(  # type: ignore[union-attr]
                        contract=contract,
                        end_datetime="",
                        duration_str="1 D",
                        bar_size="1 day",
                    )
                    if bars:
                        close_prices[sym] = float(bars[-1]["close"])
                        time.sleep(11)
                        continue
                    # No bars returned — fall through to ParquetStore
                except (IBKRConnectionError, IBKRError, OSError):
                    logger.info(
                        "TWS fetch failed for %s — falling back to ParquetStore",
                        sym,
                        extra=_DOMAIN,
                    )

            # ParquetStore fallback
            df = store.read(sym, "STK", "1 day")
            if df is None or df.empty:
                logger.warning(
                    "No Parquet data for %s — skipping symbol",
                    sym,
                    extra=_DOMAIN,
                )
                continue

            last_close = float(df["close"].iloc[-1])
            close_prices[sym] = last_close

            # Staleness check: compare latest bar date vs finalize date
            latest_bar_date = df.index[-1]
            finalize_dt = datetime(
                int(date_str[:4]),
                int(date_str[4:6]),
                int(date_str[6:8]),
                tzinfo=UTC,
            )
            # Stale if latest bar is more than 1 calendar day before finalize date
            if latest_bar_date < finalize_dt - __import__("datetime").timedelta(days=1):
                stale_symbols.add(sym)
    finally:
        if client is not None:
            import contextlib

            with contextlib.suppress(Exception):
                client.disconnect()  # type: ignore[union-attr]

    if not close_prices:
        logger.info("No close prices obtained — nothing to finalize", extra=_DOMAIN)
        return 0

    # Determine price source
    if stale_symbols:
        price_source = "parquet_stale"
    elif not use_tws:
        price_source = "parquet"

    # Finalize cycles
    monitor = TheoreticalPerformanceMonitor.from_db_path(db_path)
    try:
        # Set first_stale_at for stale symbols if applicable
        if stale_symbols:
            now_iso = datetime.now(tz=UTC).isoformat()
            stale_conn = sqlite3.connect(str(db_path))
            try:
                stale_conn.execute(
                    "UPDATE rebalance_cycles SET first_stale_at = ? "
                    "WHERE timestamp LIKE ? AND first_stale_at IS NULL "
                    "AND status IN ('pending', 'partial')",
                    (now_iso, date_iso + "%"),
                )
                stale_conn.commit()
            finally:
                stale_conn.close()

        count = monitor.finalize_batch(date_iso, close_prices, price_source)
        logger.info(
            "Finalized %d cycle(s) for %s using source=%s",
            count,
            date_str,
            price_source,
            extra=_DOMAIN,
        )
    finally:
        monitor.close()

    return 0


def _cmd_execution_report(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the ``execution-report`` subcommand.

    Report mode (default): tabular listing of rebalance cycles.
    Summary mode (``--summary``): aggregate statistics.
    Finalize mode (``--finalize``): compute PnL for pending cycles.

    Parameters
    ----------
    args:
        Parsed CLI arguments.
    config:
        Validated system configuration.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    import json
    import sqlite3

    db_path = Path(config.storage.live_state_db).resolve()
    if not db_path.exists():
        logger.error("State DB not found: %s", db_path, extra=_DOMAIN)
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA query_only = ON")
    try:
        # Validate date filters
        date_re = re.compile(r"^\d{8}$")
        if args.start is not None and not date_re.match(args.start):
            logger.error("Invalid --start format: %s (expected YYYYMMDD)", args.start, extra=_DOMAIN)
            return 1
        if args.end is not None and not date_re.match(args.end):
            logger.error("Invalid --end format: %s (expected YYYYMMDD)", args.end, extra=_DOMAIN)
            return 1

        # Build parameterized SQL
        base_sql = (
            "SELECT rebalance_id, strategy_name, strategy_type, timestamp, "
            "submitted_orders_json, actual_fills_json, theoretical_pnl, "
            "actual_pnl, slippage_bps, status "
            "FROM rebalance_cycles WHERE 1=1"
        )
        params: list[str] = []

        if args.strategy is not None:
            base_sql += " AND strategy_name = ?"
            params.append(args.strategy)

        if args.start is not None:
            start_iso = f"{args.start[:4]}-{args.start[4:6]}-{args.start[6:8]}T00:00:00"
            base_sql += " AND timestamp >= ?"
            params.append(start_iso)

        if args.end is not None:
            # Compute next day for exclusive upper bound
            end_dt = datetime(
                int(args.end[:4]),
                int(args.end[4:6]),
                int(args.end[6:8]),
                tzinfo=UTC,
            )
            from datetime import timedelta

            next_day = end_dt + timedelta(days=1)
            next_day_iso = next_day.strftime("%Y-%m-%dT00:00:00")
            base_sql += " AND timestamp < ?"
            params.append(next_day_iso)

        base_sql += " ORDER BY timestamp ASC, strategy_name ASC"

        rows = conn.execute(base_sql, params).fetchall()

        if not rows:
            logger.info("No matching cycles found", extra=_DOMAIN)
            return 0

        # Dispatch to finalize mode if requested
        if args.finalize:
            return _finalize_execution_report(args, config, db_path)

        # Dispatch to summary mode if requested
        if args.summary:
            _print_execution_summary(rows)
            return 0

        # Default: print table
        header = (
            f"{'Date':<12} {'Strategy':<25} {'Type':<15} "
            f"{'Orders':>6} {'Fills':>5} {'Theo PnL':>12} "
            f"{'Actual PnL':>12} {'Slip(bps)':>10} {'Status':<10}"
        )
        print(f"\n{header}")
        print("-" * len(header))

        for row in rows:
            timestamp_str = str(row[3]) if row[3] else ""
            date_display = timestamp_str[:10] if len(timestamp_str) >= 10 else timestamp_str

            # Parse JSON columns safely
            try:
                orders_list = json.loads(row[4]) if row[4] else []  # type: ignore[arg-type]
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Malformed submitted_orders_json for cycle %s",
                    row[0],
                    extra=_DOMAIN,
                )
                orders_list = []

            try:
                fills_list = json.loads(row[5]) if row[5] else []  # type: ignore[arg-type]
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Malformed actual_fills_json for cycle %s",
                    row[0],
                    extra=_DOMAIN,
                )
                fills_list = []

            theo_pnl = _fmt_float(float(row[6])) if row[6] is not None else "\u2014"
            actual_pnl = _fmt_float(float(row[7])) if row[7] is not None else "\u2014"
            slippage = _fmt_float(float(row[8])) if row[8] is not None else "\u2014"

            print(
                f"{date_display:<12} {row[1]!s:<25} {row[2]!s:<15} "
                f"{len(orders_list):>6} {len(fills_list):>5} {theo_pnl:>12} "
                f"{actual_pnl:>12} {slippage:>10} {row[9]!s:<10}"
            )

        print()
        return 0
    finally:
        conn.close()


def _cmd_set_timing(args: argparse.Namespace, config: SystemConfig) -> int:
    """Set or update a strategy's execution timing preference in the registry.

    Reads the existing ``backtest_assumptions`` JSON from the registry (treating
    NULL as ``{}``), merges the new ``execution_timing`` value, validates via
    ``BacktestAssumptions``, and writes back the result. Unrecognized keys from
    prior manual edits are dropped by the round-trip through the model.

    Parameters
    ----------
    args:
        Must contain ``strategy`` (str) and ``timing`` (str, already uppercased
        by ``type=str.upper`` in argparse).
    config:
        System configuration with ``storage.strategy_registry_db``.

    Returns
    -------
    int
        0 on success, 1 on failure.
    """
    import json
    import sqlite3

    from src.strategy.models import BacktestAssumptions

    db_path = Path(config.storage.strategy_registry_db).resolve()

    try:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA busy_timeout=5000;")

            # ── Verify strategy exists ────────────────────────────────────
            row = conn.execute(
                "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?",
                (args.strategy,),
            ).fetchone()
            if row is None:
                logger.error(
                    "Strategy '%s' not found in registry at %s",
                    args.strategy,
                    db_path,
                    extra=_DOMAIN,
                )
                return 1

            # ── Read existing blob (NULL → empty dict) ────────────────────
            existing_blob: str | None = row[0]
            if existing_blob is not None:
                try:
                    existing_dict = json.loads(existing_blob)
                    if not isinstance(existing_dict, dict):
                        existing_dict = {}
                except (json.JSONDecodeError, TypeError):
                    existing_dict = {}
            else:
                existing_dict = {}

            # ── Merge + validate ──────────────────────────────────────────
            existing_dict["execution_timing"] = args.timing
            assumptions = BacktestAssumptions.model_validate(existing_dict)

            # ── Write back ────────────────────────────────────────────────
            conn.execute(
                "UPDATE strategies SET backtest_assumptions = ? WHERE strategy_name = ?",
                (assumptions.model_dump_json(), args.strategy),
            )
            conn.commit()
        finally:
            conn.close()

    except sqlite3.Error as exc:
        logger.error(
            "Database error while setting timing for '%s': %s",
            args.strategy,
            exc,
            extra=_DOMAIN,
        )
        return 1

    logger.info(
        "Updated '%s' execution_timing to '%s'",
        args.strategy,
        args.timing,
        extra=_DOMAIN,
    )
    return 0

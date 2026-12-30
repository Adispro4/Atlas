"""Data management CLI commands — download, update, normalize, ingest, reconcile.

Extracted from commands.py during C-24 (CLI decomposition).
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.cli.shared import (
    _DOMAIN,
    _parse_date,
    _progress_callback,
    _validate_bar_size,
    _validate_sec_type,
)
from src.core.errors import IBKRConnectionError, IBKRError, MarketHoursError
from src.core.request_ids import RequestIdDispenser
from src.data.historical.metadata import MetadataIndex
from src.data.historical.models import ContractSpec, EquitySpec
from src.data.historical.parquet_store import ParquetStore
from src.strategy.base_universe import BaseUniverseStrategy
from src.strategy.validation_gate import load_strategy_class


if TYPE_CHECKING:
    import argparse

    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)

_PARQUET_SEC_TYPE_PRIORITY: tuple[str, ...] = ("STK", "FUT", "OPT", "CASH")


def _resolve_universe_symbols(universe_arg: str, config: SystemConfig) -> list[str]:
    """Resolve ticker symbols from universe strategy class(es).

    When *universe_arg* is ``"all"``, iterate every strategy name in
    ``config.execution.universe_strategies``, load the class, instantiate,
    and collect the union of ``universe_symbols``.  When *universe_arg* is
    a specific strategy name, resolve symbols from that single strategy.

    Parameters
    ----------
    universe_arg:
        Either ``"all"`` or a concrete universe strategy name.
    config:
        Validated system configuration.

    Returns
    -------
    list[str]
        Sorted, deduplicated symbol list.  May be empty when ``"all"``
        is requested but ``config.execution.universe_strategies`` is empty.

    Raises
    ------
    SystemExit
        On any error loading or validating a named strategy (exit code 1).
    """
    implementations_dir = Path("src/strategy/implementations")

    if universe_arg == "all":
        strategy_names = config.execution.universe_strategies
        if not strategy_names:
            logger.info(
                "No universe strategies configured in execution.universe_strategies",
                extra=_DOMAIN,
            )
            return []

        all_symbols: set[str] = set()
        loaded_count = 0
        for name in strategy_names:
            module_path = implementations_dir / f"{name}.py"
            try:
                cls = load_strategy_class(module_path)
            except (FileNotFoundError, ImportError, TypeError) as exc:
                logger.error(
                    "Failed to load universe strategy '%s': %s",
                    name,
                    exc,
                    extra=_DOMAIN,
                )
                sys.exit(1)

            if not issubclass(cls, BaseUniverseStrategy):
                logger.error(
                    "Strategy '%s' is not a BaseUniverseStrategy subclass",
                    name,
                    extra=_DOMAIN,
                )
                sys.exit(1)

            instance = cls()
            all_symbols.update(instance.universe_symbols)
            loaded_count += 1

        logger.info(
            "Resolved %d unique symbols from %d universe strategies",
            len(all_symbols),
            loaded_count,
            extra=_DOMAIN,
        )
        return sorted(all_symbols)

    # ── Single named strategy ─────────────────────────────────────────
    module_path = implementations_dir / f"{universe_arg}.py"
    try:
        cls = load_strategy_class(module_path)
    except (FileNotFoundError, ImportError, TypeError) as exc:
        logger.error(
            "Failed to load universe strategy '%s': %s",
            universe_arg,
            exc,
            extra=_DOMAIN,
        )
        sys.exit(1)

    if not issubclass(cls, BaseUniverseStrategy):
        logger.error(
            "Strategy '%s' is not a BaseUniverseStrategy subclass",
            universe_arg,
            extra=_DOMAIN,
        )
        sys.exit(1)

    instance = cls()
    symbols = list(set(instance.universe_symbols))
    logger.info(
        "Resolved %d symbols from universe strategy '%s'",
        len(symbols),
        universe_arg,
        extra=_DOMAIN,
    )
    return sorted(symbols)


def _cmd_download(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the download subcommand.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments.
    config : SystemConfig
        Validated system configuration.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    from src.data.historical.download_service import StandaloneDownloadService

    # Check for metadata/Parquet mismatches before proceeding.
    orphaned = _warn_metadata_orphans(config)

    # Resolve --universe to a symbol list if specified
    if getattr(args, "universe", None) is not None:
        resolved = _resolve_universe_symbols(args.universe, config)
        if not resolved:
            logger.info(
                "No symbols resolved from --universe — nothing to download",
                extra=_DOMAIN,
            )
            return 0
        args.symbols = ",".join(resolved)

    # Validate sec_type (OPT/FUT not wired end-to-end)
    _validate_sec_type(args.sec_type)

    # Validate bar size
    _validate_bar_size(args.bar_size)

    # Parse dates
    start_date = _parse_date(args.start, "--start")
    end_date: datetime
    if args.end is not None:
        end_date = _parse_date(args.end, "--end")
    else:
        end_date = datetime.now(tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        logger.info(
            "No --end specified — defaulting to today (%s). "
            "Any gaps between existing data and [start, today] will be filled automatically.",
            end_date.strftime("%Y-%m-%d"),
            extra=_DOMAIN,
        )

    # Validate start < end
    if start_date >= end_date:
        logger.error(
            "Start date %s must be before end date %s",
            args.start,
            args.end if args.end else "today",
            extra=_DOMAIN,
        )
        return 1

    # Validate and parse symbols
    try:
        symbols = StandaloneDownloadService.validate_symbols(args.symbols)
    except ValueError as exc:
        logger.error("Symbol validation failed: %s", exc, extra=_DOMAIN)
        return 1

    # Construct EquitySpec instances
    specs: list[ContractSpec] = [
        EquitySpec(
            sec_type="STK",
            symbol=sym,
            exchange=args.exchange,
            primary_exchange=args.exchange,
            currency=args.currency,
        )
        for sym in symbols
    ]

    # Halt if any requested symbols have orphaned metadata (Parquet deleted
    # but metadata still present).  The user must run reconcile-metadata first.
    if orphaned:
        affected = {sym for sym in symbols if (sym, args.bar_size) in orphaned}
        if affected:
            logger.error(
                "Cannot download %s — metadata exists but Parquet files are missing. "
                "Run 'python research.py reconcile-metadata' first to clean up stale metadata.",
                ", ".join(sorted(affected)),
                extra=_DOMAIN,
            )
            return 1

    # Resolve storage paths
    storage_root = Path(config.storage.historical_data_path).resolve()
    metadata_db_path = storage_root / "metadata.sqlite"
    live_state_db_path = Path(config.storage.live_state_db).resolve()

    # Construct service
    request_id_dispenser = RequestIdDispenser(start_id=1000)
    try:
        service = StandaloneDownloadService(
            ibkr_config=config.ibkr,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
            progress_callback=_progress_callback,
        )
    except (TypeError, ValueError) as exc:
        logger.error("Failed to initialize download service: %s", exc, extra=_DOMAIN)
        return 1

    # Execute batch download
    try:
        result = service.run_batch(
            specs=specs,
            bar_size=args.bar_size,
            start_date=start_date,
            end_date=end_date,
        )
    except MarketHoursError as exc:
        logger.error(
            "Download blocked by market hours safety gate: %s",
            exc.message,
            extra=_DOMAIN,
        )
        return 1
    except IBKRConnectionError as exc:
        logger.error(
            "TWS connection failed: %s",
            exc.message,
            extra=_DOMAIN,
        )
        return 1

    # Log results summary
    logger.info(
        "Batch complete: %d contract(s) processed",
        result.total_contracts,
        extra=_DOMAIN,
    )
    for cr in result.results:
        if cr.status == "success":
            logger.info(
                "  %s: %s (%d bars)",
                cr.symbol,
                cr.status,
                cr.bars_downloaded,
                extra=_DOMAIN,
            )
        else:
            logger.warning(
                "  %s: %s — %s",
                cr.symbol,
                cr.status,
                cr.error_message or "unknown error",
                extra=_DOMAIN,
            )

    return 0


def _cmd_rates(args: argparse.Namespace, config: SystemConfig) -> int:
    """Download the daily exchange rates that are not stored yet. Returns the exit code."""
    from pydantic import ValidationError

    from src.data.historical.exchange_rates import download_rates
    from src.data.research_client import ResearchClient

    start = _parse_date(args.start, "--start").date()
    base, _, quote = args.pair.upper().partition(".")
    store = ParquetStore(Path(config.storage.historical_data_path).resolve())
    try:
        with ResearchClient(config=config.ibkr, request_id_dispenser=RequestIdDispenser(start_id=1000)) as client:
            download_rates(client, store, (base, quote), start)
    except ValidationError:
        logger.error("'%s' is not a currency pair like GBP.USD", args.pair, extra=_DOMAIN)
        return 1
    except IBKRError as exc:
        logger.error("Exchange rates not downloaded: %s", exc, extra=_DOMAIN)
        return 1
    return 0


def _cmd_accept_jump(args: argparse.Namespace, config: SystemConfig) -> int:
    """Mark a price jump as real, or take the mark back. Returns the exit code."""
    import sqlite3

    from src.data.historical.accepted_jumps import accept_jump, withdraw_jump

    day = _parse_date(args.day, "day").date()
    database = Path(config.storage.strategy_registry_db)
    try:
        if args.withdraw:
            if not withdraw_jump(database, args.symbol, day):
                logger.error("No jump of %s on %s was marked as real", args.symbol, day, extra=_DOMAIN)
                return 1
            logger.info("The jump of %s on %s is no longer marked as real", args.symbol, day, extra=_DOMAIN)
        else:
            accept_jump(database, args.symbol, day)
            logger.info("The jump of %s on %s is marked as real", args.symbol, day, extra=_DOMAIN)
    except (sqlite3.Error, OSError) as exc:
        logger.error("Cannot save the mark in %s: %s", database, exc, extra=_DOMAIN)
        return 1
    return 0


def _cmd_update(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the update subcommand — extend all tracked contracts to today.

    Queries MetadataIndex for all previously downloaded contracts, then
    for each one fetches any new data between last_downloaded_ts and now.
    Optionally filtered by --bar-size, --sec-type, and --symbols.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments.
    config : SystemConfig
        Validated system configuration.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    # Check for metadata/Parquet mismatches before proceeding.
    orphaned = _warn_metadata_orphans(config)
    if orphaned:
        logger.error(
            "Orphaned metadata detected. Run 'python research.py reconcile-metadata' before updating.",
            extra=_DOMAIN,
        )
        return 1

    # Handle --universe (mutually exclusive with --symbols, manual check)
    if getattr(args, "universe", None) is not None:
        if args.symbols is not None:
            logger.error(
                "--universe and --symbols are mutually exclusive",
                extra=_DOMAIN,
            )
            return 1
        resolved = _resolve_universe_symbols(args.universe, config)
        if not resolved:
            logger.info(
                "No symbols resolved from --universe — nothing to update",
                extra=_DOMAIN,
            )
            return 0
        args.symbols = ",".join(resolved)
        if args.bar_size is None:
            args.bar_size = "1 day"

    storage_root = Path(config.storage.historical_data_path).resolve()
    metadata_db_path = storage_root / "metadata.sqlite"

    tracked = _load_and_filter_tracked_contracts(args, metadata_db_path)
    if tracked is None:
        return 1
    if not tracked:
        return 0

    now_midnight = datetime.now(tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    # Group by (sec_type, exchange, currency, bar_size) for batch efficiency.
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for contract in tracked:
        key = (contract["sec_type"], contract["exchange"], contract["currency"], contract["bar_size"])
        groups.setdefault(key, []).append(contract)

    logger.info(
        "update: %d contract(s) to update across %d group(s)",
        len(tracked),
        len(groups),
        extra=_DOMAIN,
    )

    total_failures = 0
    live_state_db_path = Path(config.storage.live_state_db).resolve()

    for (sec_type, exchange, currency, bar_size), contracts in groups.items():
        group_result = _update_contract_group(
            config=config,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            bar_size=bar_size,
            contracts=contracts,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            end_date=now_midnight,
        )
        if group_result < 0:
            return 1
        total_failures += group_result

    logger.info("update: complete — %d failure(s)", total_failures, extra=_DOMAIN)
    _auto_repair_stale_cycles(config)
    return 1 if total_failures > 0 else 0


def _load_and_filter_tracked_contracts(
    args: argparse.Namespace,
    metadata_db_path: Path,
) -> list[dict[str, Any]] | None:
    """Load tracked contracts from metadata and apply CLI filters.

    Returns:
        Filtered list of contract dicts, empty list if nothing matches,
        or ``None`` on validation error.
    """
    from src.data.historical.download_service import StandaloneDownloadService

    metadata = MetadataIndex(metadata_db_path)
    try:
        tracked = metadata.list_tracked_contracts()
    finally:
        metadata.close()

    if not tracked:
        logger.info("No tracked contracts found in metadata — nothing to update", extra=_DOMAIN)
        return []

    if args.bar_size is not None:
        _validate_bar_size(args.bar_size)
        tracked = [c for c in tracked if c["bar_size"] == args.bar_size]

    if args.sec_type is not None:
        tracked = [c for c in tracked if c["sec_type"] == args.sec_type]

    if args.symbols is not None:
        try:
            filter_symbols = {s.upper() for s in StandaloneDownloadService.validate_symbols(args.symbols)}
        except ValueError as exc:
            logger.error("Symbol validation failed: %s", exc, extra=_DOMAIN)
            return None
        tracked = [c for c in tracked if c["symbol"] in filter_symbols]

    if not tracked:
        logger.info("No contracts match the specified filters — nothing to update", extra=_DOMAIN)

    return tracked


def _update_contract_group(
    config: SystemConfig,
    sec_type: str,
    exchange: str,
    currency: str,
    bar_size: str,
    contracts: list[dict[str, Any]],
    storage_root: Path,
    metadata_db_path: Path,
    live_state_db_path: Path,
    end_date: datetime,
) -> int:
    """Update a single group of contracts sharing the same key fields.

    Each symbol uses its OWN first/last downloaded timestamps to determine
    the date range — never another symbol's boundaries.  Symbols already
    covered through ``end_date`` are skipped entirely (no TWS call).

    Returns:
        Number of failures in this group, or -1 for a fatal error that
        should abort the entire update.
    """
    from src.data.historical.download_service import StandaloneDownloadService

    if sec_type in ("OPT", "FUT"):
        logger.warning(
            "update: skipping %d %s contract(s) — OPT/FUT not yet wired end-to-end",
            len(contracts),
            sec_type,
            extra=_DOMAIN,
        )
        return 0

    # Build per-symbol (spec, start_date) pairs, skipping already-covered symbols.
    specs_with_dates: list[tuple[ContractSpec, datetime]] = []
    for c in contracts:
        last_ts = c["last_downloaded_ts"]
        if last_ts >= end_date:
            logger.info(
                "update: %s/%s already covered through %s — skipping",
                c["symbol"],
                bar_size,
                last_ts.isoformat(),
                extra=_DOMAIN,
            )
            continue

        # Each symbol's start = its own last_downloaded_ts.  The update command
        # only fills FORWARD to today — never backward.  Backward extension
        # is the download command's job.
        symbol_start = last_ts

        spec = EquitySpec(
            sec_type="STK",
            symbol=c["symbol"],
            exchange=exchange,
            primary_exchange=exchange,
            currency=currency,
        )
        specs_with_dates.append((spec, symbol_start))

    if not specs_with_dates:
        logger.info("update: all contracts in group %s/%s already up-to-date", sec_type, bar_size, extra=_DOMAIN)
        return 0

    request_id_dispenser = RequestIdDispenser(start_id=1000)
    try:
        service = StandaloneDownloadService(
            ibkr_config=config.ibkr,
            storage_root=storage_root,
            metadata_db_path=metadata_db_path,
            live_state_db_path=live_state_db_path,
            request_id_dispenser=request_id_dispenser,
            progress_callback=_progress_callback,
        )
    except (TypeError, ValueError) as exc:
        logger.error("Failed to initialize download service: %s", exc, extra=_DOMAIN)
        return -1

    # Build batch tuples with per-symbol start dates (all share the same end_date).
    batch_tuples = [(spec, bar_size, start, end_date) for spec, start in specs_with_dates]

    try:
        result = service.run_batch_tuples(
            tuples=batch_tuples,
        )
    except MarketHoursError as exc:
        logger.error("Download blocked by market hours safety gate: %s", exc.message, extra=_DOMAIN)
        return -1
    except IBKRConnectionError as exc:
        logger.error("TWS connection failed: %s", exc.message, extra=_DOMAIN)
        return -1

    failures = 0
    for cr in result.results:
        if cr.status == "success":
            logger.info("  %s/%s: updated (%d bars)", cr.symbol, bar_size, cr.bars_downloaded, extra=_DOMAIN)
        else:
            logger.warning("  %s/%s: %s — %s", cr.symbol, bar_size, cr.status, cr.error_message, extra=_DOMAIN)
            failures += 1
    return failures


def _cmd_normalize(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the normalize subcommand.

    Runs offline gap detection and placeholder insertion for each symbol.
    No TWS connection required — uses locally stored trading schedules.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments.
    config : SystemConfig
        Validated system configuration.

    Returns
    -------
    int
        Exit code: 0 for all success/skipped, 1 for any unrecoverable error.
    """
    from src.data.historical.models import validate_symbols
    from src.data.historical.normalizer import DataNormalizer

    # Validate bar size
    _validate_bar_size(args.bar_size)

    # Parse optional date filters
    start_date: datetime | None = None
    end_date: datetime | None = None
    if args.start is not None:
        start_date = _parse_date(args.start, "--start")
    if args.end is not None:
        end_date = _parse_date(args.end, "--end")

    # Validate start < end if both provided
    if start_date is not None and end_date is not None and start_date >= end_date:
        logger.error(
            "Start date %s must be before end date %s",
            args.start,
            args.end,
            extra=_DOMAIN,
        )
        return 1

    # Validate and parse symbols
    try:
        symbols = validate_symbols(args.symbols)
    except ValueError as exc:
        logger.error("Symbol validation failed: %s", exc, extra=_DOMAIN)
        return 1

    # Resolve storage paths
    storage_root = Path(config.storage.historical_data_path).resolve()
    metadata_db_path = storage_root / "metadata.sqlite"

    # Construct collaborators
    store = ParquetStore(storage_root)
    metadata = MetadataIndex(metadata_db_path)
    normalizer = DataNormalizer(store=store, metadata=metadata)

    has_errors: bool = False

    for symbol in symbols:
        logger.info(
            "normalize: processing %s/%s/%s",
            symbol,
            args.sec_type,
            args.bar_size,
            extra=_DOMAIN,
        )

        try:
            result = normalizer.normalize(
                symbol=symbol,
                sec_type=args.sec_type,
                exchange=args.exchange,
                currency=args.currency,
                bar_size=args.bar_size,
            )

            if result.success:
                logger.info(
                    "normalize: %s — gaps_detected=%d, placeholders_inserted=%d",
                    symbol,
                    result.gaps_detected,
                    result.placeholders_inserted,
                    extra=_DOMAIN,
                )
            else:
                logger.warning(
                    "normalize: %s — failed: %s",
                    symbol,
                    result.error_message,
                    extra=_DOMAIN,
                )
                has_errors = True

        except RuntimeError as exc:
            logger.error(
                "normalize: %s — unrecoverable error: %s",
                symbol,
                exc,
                extra=_DOMAIN,
            )
            has_errors = True
        except Exception as exc:
            logger.error(
                "normalize: %s — unexpected error: %r",
                symbol,
                exc,
                extra=_DOMAIN,
            )
            has_errors = True

    metadata.close()

    return 1 if has_errors else 0


def _cmd_reconcile_metadata(config: SystemConfig) -> int:
    """Execute the reconcile-metadata subcommand.

    Scans MetadataIndex for entries whose Parquet files no longer exist
    on disk, then purges the orphaned rows from download_state,
    download_gaps, and data_gaps.

    Returns
    -------
    int
        Exit code: 0 for success.
    """
    from src.data.historical.reconciliation import reconcile_metadata

    storage_root = Path(config.storage.historical_data_path).resolve()
    metadata_db_path = storage_root / "metadata.sqlite"

    if not metadata_db_path.exists():
        logger.info("No metadata database found at %s — nothing to reconcile", metadata_db_path, extra=_DOMAIN)
        return 0

    metadata = MetadataIndex(metadata_db_path)
    store = ParquetStore(storage_root)

    try:
        result = reconcile_metadata(metadata, store)
    finally:
        metadata.close()

    if result.purged > 0:
        logger.info(
            "Reconciliation complete: %d/%d tracked contract(s) purged",
            result.purged,
            result.total_tracked,
            extra=_DOMAIN,
        )
        for orphan in result.orphaned:
            logger.info(
                "  Purged: %s/%s/%s",
                orphan["symbol"],
                orphan["sec_type"],
                orphan["bar_size"],
                extra=_DOMAIN,
            )
    else:
        logger.info(
            "Reconciliation complete: all %d tracked contract(s) have matching Parquet files",
            result.total_tracked,
            extra=_DOMAIN,
        )

    return 0


def _warn_metadata_orphans(config: SystemConfig) -> set[tuple[str, str]]:
    """Check for metadata/Parquet mismatches and log warnings.

    Called at the start of ``download`` and ``update`` commands.
    Read-only — does not modify metadata.

    Returns
    -------
    set[tuple[str, str]]
        Set of ``(symbol, bar_size)`` tuples for orphaned contracts.
        Empty set if no orphans detected.
    """
    from src.data.historical.reconciliation import detect_orphaned_metadata

    storage_root = Path(config.storage.historical_data_path).resolve()
    metadata_db_path = storage_root / "metadata.sqlite"

    if not metadata_db_path.exists():
        return set()

    metadata = MetadataIndex(metadata_db_path)
    store = ParquetStore(storage_root)

    try:
        orphans = detect_orphaned_metadata(metadata, store)
    finally:
        metadata.close()

    if orphans:
        symbols = ", ".join(f"{o['symbol']}/{o['bar_size']}" for o in orphans)
        logger.warning(
            "Metadata references %d contract(s) with no Parquet file on disk: %s. "
            "Run 'python research.py reconcile-metadata' to clean up.",
            len(orphans),
            symbols,
            extra=_DOMAIN,
        )

    return {(o["symbol"], o["bar_size"]) for o in orphans}


def _auto_repair_stale_cycles(config: SystemConfig) -> None:
    """Re-finalize stale cycles using fresh ParquetStore data.

    Called automatically after ``_cmd_update`` completes. Queries cycles
    with ``price_source='parquet_stale'`` and re-runs PnL finalization
    with the latest available Parquet close prices.  ``first_stale_at``
    is preserved by design — ``finalize_cycle_pnl()`` does not touch it.

    Parameters
    ----------
    config:
        Validated system configuration.
    """
    import json

    # Architectural exception: auto-repair imports TheoreticalPerformanceMonitor
    # from the execution package to call finalize_cycle_pnl().
    from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor

    state_db_path = Path(config.storage.live_state_db).resolve()
    if not state_db_path.exists():
        return

    monitor = TheoreticalPerformanceMonitor.from_db_path(state_db_path)
    try:
        stale = monitor.get_stale_cycles()
        if not stale:
            return

        store = ParquetStore(Path(config.storage.historical_data_path).resolve())

        for cycle in stale:
            rebalance_id = str(cycle["rebalance_id"])
            timestamp_str = str(cycle["timestamp"]) if cycle["timestamp"] else ""
            cycle_date = timestamp_str[:10]  # YYYY-MM-DD
            orders_json = cycle.get("submitted_orders_json")

            # Extract unique entry-order symbols
            entry_symbols: set[str] = set()
            if orders_json:
                try:
                    orders = json.loads(str(orders_json))
                    for order in orders:
                        if isinstance(order, dict) and order.get("parent_id") is None:
                            sym = order.get("symbol")
                            if sym:
                                entry_symbols.add(sym)
                except (json.JSONDecodeError, TypeError):
                    pass

            if not entry_symbols:
                continue

            # Build close prices from ParquetStore
            close_prices: dict[str, float] = {}
            for sym in sorted(entry_symbols):
                df = None
                for sec_type in _PARQUET_SEC_TYPE_PRIORITY:
                    df = store.read(sym, sec_type, "1 day")
                    if df is not None and not df.empty:
                        break
                else:
                    df = None
                if df is None or df.empty:
                    continue
                # Get latest close where bar date <= cycle date
                if cycle_date:
                    mask = df.index <= cycle_date
                    filtered = df.loc[mask]
                    if filtered.empty:
                        continue
                    close_prices[sym] = float(filtered["close"].iloc[-1])
                else:
                    close_prices[sym] = float(df["close"].iloc[-1])

            if close_prices:
                monitor.finalize_cycle_pnl(rebalance_id, close_prices, "parquet")
                logger.info(
                    "Auto-repaired stale cycle %s with ParquetStore prices",
                    rebalance_id,
                    extra=_DOMAIN,
                )
    finally:
        monitor.close()


def _cmd_ingest(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the ingest subcommand — import user-sourced OHLCV data.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments.
    config : SystemConfig
        Validated system configuration.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    import time

    from pydantic import ValidationError

    from src.data.historical.ingest import DataIngester, IngestConfig
    from src.data.historical.normalizer import DataNormalizer

    # --- File path validation FIRST (before IngestConfig construction) ---
    file_path = Path(args.file).resolve()
    if not file_path.exists():
        logger.error(
            "File not found: %s",
            file_path,
            extra=_DOMAIN,
        )
        return 1
    if not file_path.is_file():
        logger.error(
            "Not a file: %s",
            file_path,
            extra=_DOMAIN,
        )
        return 1

    # --- Mutual exclusion: --merge and --overwrite ---
    if args.merge and args.overwrite:
        logger.error(
            "--merge and --overwrite are mutually exclusive",
            extra=_DOMAIN,
        )
        return 1

    # --- Map flags to overlap_policy ---
    if args.merge:
        overlap_policy = "merge"
    elif args.overwrite:
        overlap_policy = "overwrite"
    else:
        overlap_policy = "reject"

    # --- Build IngestConfig (Pydantic validation) ---
    try:
        ingest_config = IngestConfig(
            file_path=file_path,
            symbol=args.symbol,
            bar_size=args.bar_size,
            sec_type=args.sec_type,
            exchange=args.exchange,
            currency=args.currency,
            timezone=args.timezone,
            delimiter=args.delimiter,
            source_label=args.source_label,
            overlap_policy=overlap_policy,
            skip_normalize=args.skip_normalize,
            timestamp_col=args.timestamp_col,
            open_col=args.open_col,
            high_col=args.high_col,
            low_col=args.low_col,
            close_col=args.close_col,
            volume_col=args.volume_col,
        )
    except ValidationError as exc:
        logger.error(
            "Invalid ingest configuration: %s",
            exc,
            extra=_DOMAIN,
        )
        return 1

    # --- Construct collaborators ---
    storage_root = Path(config.storage.historical_data_path).resolve()
    metadata_db_path = storage_root / "metadata.sqlite"

    store = ParquetStore(storage_root)
    metadata = MetadataIndex(metadata_db_path)

    normalizer: DataNormalizer | None = None
    if not args.skip_normalize:
        normalizer = DataNormalizer(store=store, metadata=metadata)

    ingester = DataIngester(store=store, metadata=metadata, normalizer=normalizer)

    # --- Execute ingest ---
    start_time = time.perf_counter()
    result = ingester.ingest(ingest_config)
    elapsed = time.perf_counter() - start_time

    if not result.success:
        logger.error(
            "Ingest failed for %s/%s: %s",
            args.symbol,
            args.bar_size,
            result.error_message,
            extra=_DOMAIN,
        )
        return 1

    # --- Log structured summary at INFO ---
    norm_status = "skipped"
    if result.normalization_result is not None:
        norm_status = (
            f"gaps={result.normalization_result.gaps_detected}, "
            f"placeholders={result.normalization_result.placeholders_inserted}"
        )

    logger.info(
        "Ingest complete: symbol=%s, bar_size=%s, rows_imported=%d, rows_rejected=%d, "
        "path=%s, normalization=%s, elapsed=%.1fs",
        args.symbol,
        args.bar_size,
        result.rows_imported,
        result.rows_rejected,
        result.parquet_path,
        norm_status,
        elapsed,
        extra=_DOMAIN,
    )

    return 0

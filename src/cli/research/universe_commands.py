"""Universe strategy CLI commands — universe-backtest.

Extracted from commands.py during C-24 (CLI decomposition).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.cli.shared import (
    _DOMAIN,
    _parse_date,
)
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    import argparse

    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)


def _cmd_universe_backtest(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the ``universe-backtest`` subcommand."""
    import hashlib
    import json
    import sqlite3

    from src.backtest.metrics import MetricsCalculator, format_stats
    from src.backtest.universe_adapter import UniverseBacktestAdapter
    from src.strategy.base_universe import BaseUniverseStrategy, load_universe
    from src.strategy.validation_gate import (
        load_strategy_class,
        validate_strategy_module,
        verify_universe_strategy_determinism,
    )

    # ── 1. Load strategy class ────────────────────────────────────────────
    strategy_path = Path(args.strategy).resolve()
    if not strategy_path.exists():
        logger.error("Strategy file not found: %s", strategy_path, extra=_DOMAIN)
        return 1

    try:
        strategy_class = load_strategy_class(strategy_path)
    except (TypeError, ImportError, OSError) as exc:
        logger.error("Failed to load strategy from '%s': %s", strategy_path, exc, extra=_DOMAIN)
        return 1

    if not (isinstance(strategy_class, type) and issubclass(strategy_class, BaseUniverseStrategy)):
        logger.error(
            "'%s' is not a BaseUniverseStrategy subclass. Use 'sweep' for single-symbol strategies.",
            strategy_class.__name__,
            extra=_DOMAIN,
        )
        return 1

    # ── 2. Resolve universe file ──────────────────────────────────────────
    universe_arg = args.universe
    universe_path = Path(universe_arg)
    searched_paths: list[Path] = [universe_path]

    if not universe_path.exists():
        yaml_fallback = Path("research") / "universes" / f"{universe_arg}.yaml"
        json_fallback = Path("research") / "universes" / f"{universe_arg}.json"
        searched_paths.extend([yaml_fallback, json_fallback])

        if yaml_fallback.exists():
            universe_path = yaml_fallback
        elif json_fallback.exists():
            universe_path = json_fallback
        else:
            logger.error(
                "Universe file not found. Searched: %s",
                ", ".join(str(p) for p in searched_paths),
                extra=_DOMAIN,
            )
            return 1

    try:
        symbols = load_universe(universe_path)
    except (FileNotFoundError, ValueError) as exc:
        logger.error("Invalid universe file '%s': %s", universe_path, exc, extra=_DOMAIN)
        return 1

    # ── 3. Validate strategy module ───────────────────────────────────────
    validation_result = validate_strategy_module(strategy_path)
    if not validation_result.is_valid:
        logger.error(
            "Strategy validation failed for '%s': %d violation(s)",
            strategy_path.name,
            len(validation_result.violations),
            extra=_DOMAIN,
        )
        for v in validation_result.violations:
            logger.error("  [%s] %s (%s)", v.severity, v.description, v.source_location, extra=_DOMAIN)
        return 1

    # ── 4. Determinism check ──────────────────────────────────────────────
    if not verify_universe_strategy_determinism(strategy_class):
        logger.error("Determinism check FAILED for '%s'", strategy_class.__name__, extra=_DOMAIN)
        return 1

    # ── 5. Resolve start/end dates ────────────────────────────────────────
    historical_data_path = Path(config.storage.historical_data_path).resolve()
    parquet_store = ParquetStore(storage_root=historical_data_path)

    start_date = _parse_date(args.start, "start") if args.start else None
    end_date = _parse_date(args.end, "end") if args.end else None

    if start_date is None or end_date is None:
        # Resolve from ParquetStore data ranges
        min_date = None
        max_date = None
        for sym in symbols:
            df = parquet_store.read(sym, args.sec_type, args.bar_size)
            if df is not None and len(df) > 0:
                sym_min = df.index.min().date()
                sym_max = df.index.max().date()
                if min_date is None or sym_min < min_date:
                    min_date = sym_min
                if max_date is None or sym_max > max_date:
                    max_date = sym_max

        if min_date is None or max_date is None:
            logger.error(
                "No data found in ParquetStore for symbols %s (sec_type=%s, bar_size=%s)",
                symbols[:5],
                args.sec_type,
                args.bar_size,
                extra=_DOMAIN,
            )
            return 1

        if start_date is None:
            start_date = min_date
        if end_date is None:
            end_date = max_date

    if start_date >= end_date:
        logger.error("start_date (%s) must be before end_date (%s)", start_date, end_date, extra=_DOMAIN)
        return 1

    # ── 6. Run backtest ───────────────────────────────────────────────────
    try:
        strategy_instance = strategy_class()
    except Exception as exc:
        logger.error("Cannot instantiate strategy '%s': %s", strategy_class.__name__, exc, extra=_DOMAIN)
        return 1

    adapter = UniverseBacktestAdapter(
        parquet_store=parquet_store,
        config=config,
        metrics_calculator=MetricsCalculator(),
    )

    try:
        result = adapter.run(
            strategy=strategy_instance,
            sec_type=args.sec_type,
            start_date=start_date,
            end_date=end_date,
            initial_capital=args.initial_capital,
            universe_name=universe_path.stem,
            rebalance_fixed_cost_usd=args.rebalance_cost,
        )
    except (ValueError, RuntimeError) as exc:
        logger.error("Universe backtest failed: %s", exc, extra=_DOMAIN)
        return 1

    # ── 7. Print performance summary ──────────────────────────────────────
    print(format_stats(result.is_metrics, title="In-Sample Performance"))
    print(format_stats(result.oos_metrics, title="Out-of-Sample Performance"))

    # ── 8. Print turnover summary ─────────────────────────────────────────
    tm = result.turnover_metrics
    print(f"\n{'─' * 50}")
    print(" Turnover Summary")
    print(f"{'─' * 50}")
    print(f"  {'Mean Turnover':<28s} {tm.get('mean_turnover', 0.0):.4f}")
    print(f"  {'Annualized Turnover':<28s} {tm.get('annualized_turnover', 0.0):.2f}")
    print(f"  {'Total Trades':<28s} {int(tm.get('total_trades', 0))}")
    print(f"  {'Total Cost (USD)':<28s} ${tm.get('total_cost_usd', 0.0):.2f}")
    print(f"  {'Symbols Traded':<28s} {result.symbols_traded}")
    print(f"  {'Rebalance Count':<28s} {len(result.rebalance_dates)}")
    if result.timeout_exceeded_rebalances > 0:
        print(f"  {'Timeout Exceeded':<28s} {result.timeout_exceeded_rebalances}")
    print(f"{'─' * 50}\n")

    # ── 9. Register if requested ──────────────────────────────────────────
    if args.register:
        registry_db_path = Path(config.storage.strategy_registry_db).resolve()
        source_hash = hashlib.sha256(strategy_path.read_bytes()).hexdigest()

        metrics_blob = {
            "is_metrics": result.is_metrics,
            "oos_metrics": result.oos_metrics,
            "universe_metrics": {
                "mean_turnover": tm.get("mean_turnover", 0.0),
                "annualized_turnover": tm.get("annualized_turnover", 0.0),
                "total_trades": int(tm.get("total_trades", 0)),
                "holdings_per_rebalance": result.holdings_per_rebalance,
                "per_rebalance_turnover": result.per_rebalance_turnover,
            },
            "universe_name": result.universe_name,
        }

        try:
            from src.backtest.zipline_portfolio_engine import _init_registry_db

            _init_registry_db(registry_db_path)

            with sqlite3.connect(str(registry_db_path)) as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO strategies
                    (strategy_name, source_hash, optimized_parameters, oos_split_ratio,
                     oos_bar_count, is_bar_count, timestamp, status, metrics_json, strategy_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        result.strategy_name,
                        source_hash,
                        json.dumps(strategy_instance.parameters),
                        config.backtest.oos_split_ratio,
                        len(result.equity_curve_oos),
                        len(result.equity_curve_is),
                        datetime.now(tz=UTC).isoformat(),
                        "screened",
                        json.dumps(metrics_blob),
                        "universe",
                    ),
                )
                conn.commit()

            logger.info(
                "Registered universe strategy '%s' (strategy_type='universe') to registry",
                result.strategy_name,
                extra=_DOMAIN,
            )
            print(f"  ✓ Registered '{result.strategy_name}' to Strategy Registry (type=universe)")
        except sqlite3.Error as exc:
            logger.error("Failed to register to Strategy Registry: %s", exc, extra=_DOMAIN)
            return 1

    return 0

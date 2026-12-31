"""Advanced analysis CLI commands — monte-carlo, walk-forward, trade-analysis, simulate.

Extracted from commands.py during C-24 (CLI decomposition).
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.cli.shared import (
    _DOMAIN,
    _STRATEGY_NAME_PATTERN,
    _SYMBOL_PATTERN,
    _parse_date,
    _parse_symbols_arg,
    _validate_sec_type,
)
from src.core.const import NAME_MAX_LENGTH, VALID_BAR_SIZES
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    import argparse

    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)


def _cmd_monte_carlo(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the monte-carlo subcommand.

    Runs Monte Carlo simulation on trade data regenerated from the strategy
    registry, or from a user-supplied daily equity file.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """

    import numpy as np

    from src.backtest.monte_carlo import (
        _MAX_ITERATIONS,
        _MAX_RUIN_THRESHOLDS,
        _MIN_ITERATIONS,
        _PERCENTILE_UPPER,
        _RUIN_THRESHOLD_UPPER,
        MonteCarloSimulator,
        _regenerate_trade_data,
    )
    from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN
    from src.core.errors import MonteCarloError

    max_daily_file_bytes = 100 * 1024 * 1024  # 100 MB
    max_seed = 4_294_967_295

    # ── Validate strategy name BEFORE any DB access ───────────────────────
    if not NAME_PATTERN.match(args.strategy) or len(args.strategy) > NAME_MAX_LENGTH:
        logger.error(
            "Invalid strategy name '%s'. Must match [a-z][a-z0-9_]* (max 64 chars)", args.strategy, extra=_DOMAIN
        )
        return 1

    # ── Validate bar-size if provided ─────────────────────────────────────
    if args.bar_size is not None and args.bar_size not in VALID_BAR_SIZES:
        logger.error(
            "Invalid --bar-size '%s'. Valid options: %s", args.bar_size, sorted(VALID_BAR_SIZES), extra=_DOMAIN
        )
        return 1

    # ── Validate numeric ranges ───────────────────────────────────────────
    if not (_MIN_ITERATIONS <= args.n_iterations <= _MAX_ITERATIONS):
        logger.error("--n-iterations must be in [10, 1000000], got %d", args.n_iterations, extra=_DOMAIN)
        return 1

    if args.initial_capital <= 0:
        logger.error("--initial-capital must be > 0, got %s", args.initial_capital, extra=_DOMAIN)
        return 1

    if args.block_size < 2:
        logger.error("--block-size must be >= 2, got %d", args.block_size, extra=_DOMAIN)
        return 1

    if args.seed is not None and not (0 <= args.seed <= max_seed):
        logger.error("--seed must be in [0, 4294967295], got %d", args.seed, extra=_DOMAIN)
        return 1

    # ── Parse and validate percentiles ────────────────────────────────────
    try:
        percentiles = [float(p.strip()) for p in args.percentiles.split(",")]
    except ValueError:
        logger.error("--percentiles must be comma-separated numbers, got '%s'", args.percentiles, extra=_DOMAIN)
        return 1
    if len(percentiles) > _MAX_RUIN_THRESHOLDS:
        logger.error("--percentiles must have at most 20 entries, got %d", len(percentiles), extra=_DOMAIN)
        return 1
    for p in percentiles:
        if not (0.0 < p < _PERCENTILE_UPPER):
            logger.error("Each --percentiles value must be in (0, 100), got %s", p, extra=_DOMAIN)
            return 1

    # ── Parse and validate ruin thresholds ─────────────────────────────────
    try:
        ruin_thresholds = [float(t.strip()) for t in args.ruin_thresholds.split(",")]
    except ValueError:
        logger.error("--ruin-thresholds must be comma-separated numbers", extra=_DOMAIN)
        return 1
    if len(ruin_thresholds) > _MAX_RUIN_THRESHOLDS:
        logger.error("--ruin-thresholds must have at most 20 entries, got %d", len(ruin_thresholds), extra=_DOMAIN)
        return 1
    for t in ruin_thresholds:
        if not (0.0 < t <= _RUIN_THRESHOLD_UPPER):
            logger.error("Each --ruin-thresholds value must be in (0, 100], got %s", t, extra=_DOMAIN)
            return 1

    # ── Load trade data or daily equity ───────────────────────────────────
    trade_pnls = None
    trade_records = None
    daily_equity = None
    bar_size = args.bar_size

    if args.daily_equity_file is not None:
        # Load daily equity from file
        eq_path = Path(args.daily_equity_file)
        if not eq_path.exists():
            logger.error("Daily equity file not found: %s", eq_path, extra=_DOMAIN)
            return 1
        file_size = eq_path.stat().st_size
        if file_size > max_daily_file_bytes:
            logger.error(
                "Daily equity file too large: %d bytes (max %d)",
                file_size,
                max_daily_file_bytes,
                extra=_DOMAIN,
            )
            return 1
        values: list[float] = []
        for line_no, line in enumerate(eq_path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                values.append(float(stripped))
            except ValueError:
                logger.error(
                    "Non-numeric value on line %d of %s: '%s'",
                    line_no,
                    eq_path,
                    stripped,
                    extra=_DOMAIN,
                )
                return 1
        daily_equity = np.array(values, dtype=np.float64)
    else:
        # Regenerate trade data from registry
        storage_root = Path(config.storage.historical_data_path).resolve()
        store = ParquetStore(storage_root)
        registry_db_path = Path(config.storage.strategy_registry_db).resolve()
        try:
            equity_curve, trade_pnls, trade_records, bar_size_from_db = _regenerate_trade_data(
                strategy_name=args.strategy,
                system_config=config,
                parquet_store=store,
                registry_db_path=registry_db_path,
                symbol=getattr(args, "symbol", None),
                sec_type=getattr(args, "sec_type", "STK"),
            )
            if bar_size is None:
                bar_size = bar_size_from_db
        except MonteCarloError as exc:
            logger.error("Trade data regeneration failed: %s", exc.message, extra=_DOMAIN)
            return 1

    # ── Construct simulator and run ───────────────────────────────────────
    registry_db_path = Path(config.storage.strategy_registry_db).resolve()
    output_dir = Path(".")

    sim = MonteCarloSimulator(registry_db_path=registry_db_path, output_dir=output_dir)

    try:
        result = sim.run(
            trade_pnls=trade_pnls,
            trade_records=trade_records,
            daily_equity=daily_equity,
            method=args.method,
            n_iterations=args.n_iterations,
            equity_mode=args.equity_mode,
            initial_capital=args.initial_capital,
            percentiles=percentiles,
            ruin_thresholds_pct=ruin_thresholds,
            block_size=args.block_size,
            distribution=args.distribution,
            random_seed=args.seed,
            bar_size=bar_size,
            strategy_name=args.strategy,
            show_best_worst=args.show_best_worst,
        )
    except (MonteCarloError, ValueError, TypeError) as exc:
        logger.error("Monte Carlo simulation failed: %s", exc, extra=_DOMAIN)
        return 1
    except ImportError as exc:
        logger.error("Missing dependency: %s", exc, extra=_DOMAIN)
        return 1

    # ── Summary output ────────────────────────────────────────────────────
    p50 = result.percentile_results.get("total_return", {}).get(50.0)
    p5 = result.percentile_results.get("total_return", {}).get(5.0)
    p95 = result.percentile_results.get("total_return", {}).get(95.0)
    dd_median = result.drawdown_distribution.median

    logger.info(
        "MC result: method=%s, iterations=%d, "
        "total_return [P5=%.4f, P50=%.4f, P95=%.4f], "
        "median_drawdown=%.2f%%, "
        "ruin_probs=%s, "
        "output_dir=%s",
        result.method,
        result.n_iterations,
        p5 if p5 is not None else float("nan"),
        p50 if p50 is not None else float("nan"),
        p95 if p95 is not None else float("nan"),
        dd_median if dd_median is not None else float("nan"),
        [(rp.threshold_pct, rp.probability) for rp in result.ruin_probabilities],
        output_dir,
        extra=_DOMAIN,
    )

    return 0


def _cmd_walk_forward(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the walk-forward subcommand.

    Runs Walk-Forward Analysis for each requested symbol sequentially.

    Returns
    -------
    int
        Exit code: 0 if at least one symbol succeeded, 1 if all failed.
    """
    from src.backtest.metrics import METRIC_REGISTRY
    from src.backtest.walk_forward import WalkForwardAnalyzer
    from src.core.errors import DataNotAvailableError, WalkForwardError

    # ── Validate strategy name BEFORE any DB/file access ──────────────────
    if not _STRATEGY_NAME_PATTERN.match(args.strategy) or len(args.strategy) > NAME_MAX_LENGTH:
        logger.error(
            "Invalid strategy name '%s'. Must match [a-z][a-z0-9_]* (max 64 chars)", args.strategy, extra=_DOMAIN
        )
        return 1

    # ── Validate symbols ──────────────────────────────────────────────────
    symbols = _parse_symbols_arg(args.symbols)
    max_symbols = 50
    if not symbols:
        logger.error("--symbols must contain at least one symbol.", extra=_DOMAIN)
        return 1
    for sym in symbols:
        if not _SYMBOL_PATTERN.match(sym):
            logger.error("Invalid symbol '%s'. Must match %s.", sym, _SYMBOL_PATTERN.pattern, extra=_DOMAIN)
            return 1
    if len(symbols) > max_symbols:
        logger.error("Too many symbols: %d (max %d).", len(symbols), max_symbols, extra=_DOMAIN)
        return 1

    # ── Validate bar-size ─────────────────────────────────────────────────
    if args.bar_size not in VALID_BAR_SIZES:
        logger.error(
            "Invalid --bar-size '%s'. Valid options: %s",
            args.bar_size,
            sorted(VALID_BAR_SIZES),
            extra=_DOMAIN,
        )
        return 1

    # ── Validate mode ─────────────────────────────────────────────────────
    if args.mode not in ("rolling", "anchored"):
        logger.error("Invalid --mode '%s'. Must be 'rolling' or 'anchored'.", args.mode, extra=_DOMAIN)
        return 1

    # ── Validate metric ───────────────────────────────────────────────────
    if args.metric not in METRIC_REGISTRY:
        logger.error(
            "Invalid --metric '%s'. Valid options: %s",
            args.metric,
            sorted(METRIC_REGISTRY.keys()),
            extra=_DOMAIN,
        )
        return 1

    # ── Validate wfe-threshold ────────────────────────────────────────────
    wfe_threshold_max = 10.0
    if not (0.0 <= args.wfe_threshold <= wfe_threshold_max):
        logger.error(
            "--wfe-threshold %.2f outside valid range [0.0, %.1f].",
            args.wfe_threshold,
            wfe_threshold_max,
            extra=_DOMAIN,
        )
        return 1

    # ── Validate positive integers if provided ────────────────────────────
    for arg_name, arg_val in [
        ("--is-bars", args.is_bars),
        ("--oos-bars", args.oos_bars),
        ("--n-windows", args.n_windows),
    ]:
        if arg_val is not None and arg_val <= 0:
            logger.error("%s must be a positive integer, got %d.", arg_name, arg_val, extra=_DOMAIN)
            return 1

    # ── Validate ratios if provided ───────────────────────────────────────
    for arg_name, arg_val in [("--is-ratio", args.is_ratio), ("--oos-ratio", args.oos_ratio)]:
        if arg_val is not None and not (0.0 < arg_val < 1.0):
            logger.error("%s must be in (0.0, 1.0) exclusive, got %s.", arg_name, arg_val, extra=_DOMAIN)
            return 1

    # ── Default partitioning ──────────────────────────────────────────────
    is_bars = args.is_bars
    oos_bars = args.oos_bars
    n_windows = args.n_windows
    is_ratio = args.is_ratio
    oos_ratio = args.oos_ratio
    default_is_bars = 252
    default_oos_bars = 63

    # No partitioning mode specified → default to mode (a)
    if is_bars is None and oos_bars is None and n_windows is None and is_ratio is None:
        is_bars = default_is_bars
        oos_bars = default_oos_bars

    # ── Parse dates ───────────────────────────────────────────────────────
    start_date = _parse_date(args.start, "--start") if args.start else None
    end_date = _parse_date(args.end, "--end") if args.end else None

    # ── Resolve strategy class ────────────────────────────────────────────
    strategy_path = Path("src") / "strategy" / "implementations" / f"{args.strategy}.py"
    from src.strategy.validation_gate import load_strategy_class

    try:
        strategy_class = load_strategy_class(strategy_path)
    except (FileNotFoundError, ImportError, TypeError) as exc:
        logger.error("Failed to load strategy '%s': %s", args.strategy, exc, extra=_DOMAIN)
        return 1

    # ── Load data and run per symbol ──────────────────────────────────────
    storage_root = Path(config.storage.historical_data_path).resolve()
    store = ParquetStore(storage_root)
    registry_db_path = Path(config.storage.strategy_registry_db).resolve()

    sensitivity_analyzer = None
    if args.run_sensitivity:
        from src.backtest.sensitivity import SensitivityAnalyzer

        sensitivity_analyzer = SensitivityAnalyzer(
            system_config=config,
            registry_db_path=registry_db_path,
        )

    analyzer = WalkForwardAnalyzer(
        system_config=config,
        registry_db_path=registry_db_path,
        output_dir=Path("."),
        sensitivity_analyzer=sensitivity_analyzer,
    )

    # Per-symbol execution
    results_summary: list[tuple[str, object]] = []
    failures = 0

    for sym in symbols:
        try:
            df = store.read(sym, args.sec_type, args.bar_size)
            if df is None:
                logger.error("No Parquet data for %s (%s, %s).", sym, args.sec_type, args.bar_size, extra=_DOMAIN)
                failures += 1
                continue

            result = analyzer.run(
                strategy_class=strategy_class,
                price_data=df,
                symbol=sym,
                bar_size=args.bar_size,
                sec_type=args.sec_type,
                mode=args.mode,
                is_bars=is_bars,
                oos_bars=oos_bars,
                n_windows=n_windows,
                is_ratio=is_ratio,
                oos_ratio=oos_ratio if oos_ratio is not None else 0.30,
                optimization_metric=args.metric,
                wfe_threshold=args.wfe_threshold,
                run_sensitivity=args.run_sensitivity,
                export_json=args.export_json,
                generate_report=True,
                start_date=start_date,
                end_date=end_date,
            )
            results_summary.append((sym, result))

        except (DataNotAvailableError, ValueError, WalkForwardError) as exc:
            logger.error("WFA failed for symbol %s: %s", sym, exc, extra=_DOMAIN)
            failures += 1

    # ── Summary table ─────────────────────────────────────────────────────
    if results_summary:
        _print_wfa_summary(results_summary)

    if not results_summary:
        logger.error("All %d symbols failed.", len(symbols), extra=_DOMAIN)
        return 1

    return 0


def _print_wfa_summary(results: list[tuple[str, object]]) -> None:
    """Log walk-forward analysis summary table."""
    header = f"{'Symbol':<10} {'Windows':<8} {'WFE':<8} {'Interpretation':<16} {'Stability':<10} {'OOS Sharpe':<10}"
    lines = [
        "=" * 70,
        "Walk-Forward Analysis Summary",
        "=" * 70,
        header,
        "-" * 70,
    ]
    for sym, result in results:
        wfe_str = f"{result.wfe:.4f}" if result.wfe is not None else "N/A"  # type: ignore[union-attr]
        stability_str = (
            f"{result.overall_parameter_stability:.4f}"  # type: ignore[union-attr]
            if result.overall_parameter_stability is not None  # type: ignore[union-attr]
            else "N/A"
        )
        oos_sharpe = result.aggregate_oos_metrics.get("sharpe")  # type: ignore[union-attr]
        oos_str = (
            f"{oos_sharpe:.4f}"
            if oos_sharpe is not None and isinstance(oos_sharpe, float) and math.isfinite(oos_sharpe)
            else "N/A"
        )
        lines.append(
            f"{sym:<10} {result.n_windows_completed:<8} {wfe_str:<8} "  # type: ignore[union-attr]
            f"{result.wfe_interpretation:<16} {stability_str:<10} {oos_str:<10}"  # type: ignore[union-attr]
        )
    lines.append("=" * 70)
    logger.info("\n%s", "\n".join(lines), extra=_DOMAIN)


def _cmd_trade_analysis(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the trade-analysis subcommand.

    Regenerates trade data from the strategy registry, then runs MAE/MFE
    analysis with charts and persistence.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    import json as json_mod

    from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
    from src.backtest.trade_analysis import (
        INDICATOR_DISPATCH,
        EntryFactorConfig,
        TradeAnalyzer,
        adapt_from_numpy,
    )
    from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN

    # ── Validate strategy name ────────────────────────────────────────────
    if not NAME_PATTERN.match(args.strategy) or len(args.strategy) > NAME_MAX_LENGTH:
        logger.error(
            "Invalid strategy name '%s'. Must match [a-z][a-z0-9_]* (max 64 chars)", args.strategy, extra=_DOMAIN
        )
        return 1

    # ── Validate bar-size ─────────────────────────────────────────────────
    if args.bar_size not in VALID_BAR_SIZES:
        logger.error("Invalid --bar-size '%s'. Valid: %s", args.bar_size, sorted(VALID_BAR_SIZES), extra=_DOMAIN)
        return 1

    # ── Validate bins ─────────────────────────────────────────────────────
    if args.bins < 2 or args.bins > 200:
        logger.error("--bins must be in [2, 200], got %d", args.bins, extra=_DOMAIN)
        return 1

    # ── Validate dates ────────────────────────────────────────────────────
    start_dt = _parse_date(args.start) if args.start else None
    end_dt = _parse_date(args.end) if args.end else None
    if start_dt is not None and end_dt is not None and start_dt >= end_dt:
        logger.error("--start must be before --end", extra=_DOMAIN)
        return 1

    # ── Validate entry factor ─────────────────────────────────────────────
    ef_config: EntryFactorConfig | None = None
    if args.entry_factor_params is not None and args.entry_factor is None:
        logger.error("--entry-factor-params requires --entry-factor", extra=_DOMAIN)
        return 1
    if args.entry_factor is not None:
        if args.entry_factor not in INDICATOR_DISPATCH:
            logger.error(
                "Invalid --entry-factor '%s'. Available: %s",
                args.entry_factor,
                sorted(INDICATOR_DISPATCH.keys()),
                extra=_DOMAIN,
            )
            return 1
        ef_params: dict[str, int | float] = {}
        if args.entry_factor_params is not None:
            try:
                parsed = json_mod.loads(args.entry_factor_params)
            except json_mod.JSONDecodeError:
                logger.error("--entry-factor-params is not valid JSON", extra=_DOMAIN)
                return 1
            if not isinstance(parsed, dict):
                logger.error("--entry-factor-params must be a flat JSON object", extra=_DOMAIN)
                return 1
            for k, v in parsed.items():
                if not isinstance(v, int | float) or isinstance(v, bool):
                    logger.error("--entry-factor-params values must be int or float, got %s=%r", k, v, extra=_DOMAIN)
                    return 1
            ef_params = parsed
        ef_config = EntryFactorConfig(indicator_name=args.entry_factor, params=ef_params)

    # ── Validate price-bar-size ───────────────────────────────────────────
    if args.price_bar_size is not None:
        if args.price_bar_size not in VALID_BAR_SIZES:
            logger.error("Invalid --price-bar-size '%s'", args.price_bar_size, extra=_DOMAIN)
            return 1
        from src.core.const import BAR_PERIOD_SECONDS

        if BAR_PERIOD_SECONDS[args.price_bar_size] >= BAR_PERIOD_SECONDS[args.bar_size]:
            logger.error(
                "--price-bar-size '%s' must be finer than --bar-size '%s'",
                args.price_bar_size,
                args.bar_size,
                extra=_DOMAIN,
            )
            return 1

    # ── Load strategy from registry ───────────────────────────────────────
    from src.data.historical.parquet_store import ParquetStore

    registry_db = Path(config.storage.strategy_registry_db)
    if not registry_db.is_file():
        logger.error("Strategy registry DB not found: %s", registry_db, extra=_DOMAIN)
        return 1

    import sqlite3

    conn = sqlite3.connect(str(registry_db))
    try:
        row = conn.execute(
            "SELECT optimized_parameters, metrics_json FROM strategies WHERE strategy_name = ?",
            (args.strategy,),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        conn2 = sqlite3.connect(str(registry_db))
        try:
            names = [r[0] for r in conn2.execute("SELECT strategy_name FROM strategies").fetchall()]
        finally:
            conn2.close()
        logger.error(
            "Strategy '%s' not found in registry. Available: %s",
            args.strategy,
            names,
            extra=_DOMAIN,
        )
        return 1

    opt_params_raw, metrics_json_raw = row
    try:
        opt_params: dict[str, object] = json_mod.loads(opt_params_raw) if opt_params_raw else {}
    except (json_mod.JSONDecodeError, TypeError):
        logger.error("Cannot parse optimized_parameters for '%s'", args.strategy, extra=_DOMAIN)
        return 1

    # ── Load strategy class ───────────────────────────────────────────────
    from src.strategy.validation_gate import load_strategy_class

    strategy_module = Path("src/strategy/implementations") / f"{args.strategy}.py"
    try:
        strategy_cls = load_strategy_class(strategy_module)
    except (FileNotFoundError, ImportError, TypeError) as exc:
        logger.error("Failed to load strategy class '%s': %s", args.strategy, exc, extra=_DOMAIN)
        return 1

    # ── Determine trade side ──────────────────────────────────────────────
    side: str = "LONG"
    try:
        instance = strategy_cls(parameters=opt_params)
        ps = getattr(instance, "parameter_space", None)
        if ps is not None and hasattr(ps, "short_entry_rules") and ps.short_entry_rules:
            side = "SHORT"
    except Exception:
        logger.debug("Could not determine side from parameter_space; defaulting to LONG", extra=_DOMAIN)

    # ── Process each symbol ───────────────────────────────────────────────
    symbols = _parse_symbols_arg(args.symbols)
    parquet_store = ParquetStore(Path(config.storage.historical_data_path))
    sec_type = _validate_sec_type(args.sec_type)
    output_dir = Path("research") / "trade_analysis"
    analyzer = TradeAnalyzer(registry_db_path=registry_db, output_dir=output_dir)

    for sym in symbols:
        df = parquet_store.read(sym, sec_type, args.bar_size)
        if df is None or len(df) == 0:
            logger.error(
                "No price data for %s (%s). Run: research.py download --symbols %s --bar-size '%s'",
                sym,
                args.bar_size,
                sym,
                args.bar_size,
                extra=_DOMAIN,
            )
            return 1

        # Date filtering
        if start_dt is not None:
            import pandas as pd

            df = df[df.index >= pd.Timestamp(start_dt, tz="UTC")]
        if end_dt is not None:
            import pandas as pd

            df = df[df.index <= pd.Timestamp(end_dt, tz="UTC")]

        # ── Regenerate trades via single-pass backtest ────────────────────
        from src.backtest.vectorbt_screener import VectorbtAdapter
        from src.indicators.adapter import DataFrameAdapter

        close = DataFrameAdapter.extract(df, "close")
        try:
            _eq, _pnls, trade_recs = VectorbtAdapter.execute_vectorized(
                strategy_cls=strategy_cls,
                close=close,
                params=opt_params,
                initial_capital=100_000.0,
                commission_per_share=0.005,
                commission_minimum=1.0,
                commission_maximum_pct=0.5,
                slippage_bps=float(config.backtest.default_slippage_bps),
            )
        except Exception as exc:
            logger.error("Backtest failed for %s: %s", sym, exc, extra=_DOMAIN)
            return 1

        if trade_recs.dtype != TRADE_RECORD_DTYPE or len(trade_recs) == 0:
            logger.error("Zero trades generated for %s — nothing to analyse", sym, extra=_DOMAIN)
            return 1

        trades = adapt_from_numpy(trade_recs, close, side=side, quantity=1.0)

        # ── Load finer-resolution price data if requested ─────────────────
        finer_df = None
        if args.price_bar_size is not None:
            finer_df = parquet_store.read(sym, sec_type, args.price_bar_size)
            if finer_df is None or len(finer_df) == 0:
                logger.warning(
                    "No finer-resolution data for %s (%s); falling back to %s",
                    sym,
                    args.price_bar_size,
                    args.bar_size,
                    extra=_DOMAIN,
                )
                finer_df = None

        result = analyzer.analyze(
            trades=trades,
            price_df=df,
            bar_size=args.bar_size,
            strategy_name=args.strategy,
            symbol=sym,
            value_mode=args.value_mode,
            price_bar_size=args.price_bar_size if finer_df is not None else None,
            finer_price_df=finer_df,
            entry_factor=ef_config,
            histogram_bins=args.bins,
        )

        # ── Log summary ─────────────────────────────────────────────────
        lines: list[str] = [
            f"{'=' * 60}",
            f"  MAE/MFE Analysis: {args.strategy} / {sym} ({args.bar_size})",
            f"{'=' * 60}",
            f"  Total trades:      {result.total_trade_count}",
            f"  Qualifying:        {result.qualifying_trade_count}",
            f"  Skipped:           {result.skipped_trade_count}",
            f"  Value mode:        {result.value_mode}",
        ]
        if result.mae_stats.mean is not None:
            lines.append(f"  MAE mean:          {result.mae_stats.mean:.4f}")
            lines.append(f"  MAE median:        {result.mae_stats.median:.4f}")
        if result.mfe_stats.mean is not None:
            lines.append(f"  MFE mean:          {result.mfe_stats.mean:.4f}")
            lines.append(f"  MFE median:        {result.mfe_stats.median:.4f}")
        if result.optimal_stop_distance is not None:
            lines.append(f"  Suggested stop:    {result.optimal_stop_distance:.4f} (90th pct MAE)")
        if result.optimal_target_distance is not None:
            lines.append(f"  Suggested target:  {result.optimal_target_distance:.4f} (90th pct MFE)")
        logger.info("\n%s", "\n".join(lines), extra=_DOMAIN)

    logger.info("Output directory: %s", output_dir.resolve(), extra=_DOMAIN)
    return 0


def _cmd_simulate(args: argparse.Namespace, config: SystemConfig) -> int:
    """Run a RealTest-style portfolio simulation from a YAML config file (Feature 9.7)."""
    import yaml

    from src.backtest.portfolio_simulator import PortfolioSimulator, SimulationConfig
    from src.data.historical.parquet_store import ParquetStore

    strategies, err = _parse_simulate_config(args.config, yaml.safe_load, SimulationConfig)
    if err is not None:
        logger.error("%s", err, extra=_DOMAIN)
        return 1

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if not symbols:
        logger.error("No symbols specified", extra=_DOMAIN)
        return 1

    storage_path = Path(config.storage.historical_data_path)
    parquet_store = ParquetStore(storage_path)
    registry_path = Path(config.storage.strategy_registry_db)

    simulator = PortfolioSimulator(
        parquet_store=parquet_store,
        system_config=config,
        registry_db_path=registry_path,
    )

    result = simulator.run(
        strategies=strategies,
        symbols=symbols,
        bar_size=args.bar_size,
        sec_type=args.sec_type,
        start_date=args.start,
        end_date=args.end,
        initial_capital=args.capital,
        max_positions=args.max_positions,
        max_positions_per_strategy=args.max_positions_per_strategy,
        max_position_pct=args.max_position_pct,
        label=args.label,
    )

    if result.status == "error":
        logger.error("Simulation failed: %s", result.error_message, extra=_DOMAIN)
        return 1

    _log_simulate_summary(result)
    return 0


def _parse_simulate_config(
    config_path_str: str,
    loader: Any,
    model_class: type,
) -> tuple[list[Any], str | None]:
    """Parse and validate a simulate config YAML file.

    Returns ``(strategies, None)`` on success or ``([], error_message)`` on failure.
    """
    config_path = Path(config_path_str)
    if not config_path.exists():
        return [], f"Config file not found: {config_path}"

    try:
        with config_path.open() as f:
            raw = loader(f)
    except Exception as exc:
        return [], f"Failed to read config file {config_path}: {exc}"

    if raw is None:
        return [], f"Config file {config_path} is empty"

    try:
        if isinstance(raw, list):
            strategies = [model_class(**item) for item in raw]
        elif isinstance(raw, dict):
            strategies = [model_class(**raw)]
        else:
            return [], f"Config file must contain a YAML mapping or sequence, got {type(raw).__name__}"
    except Exception as exc:
        return [], f"Config validation failed: {exc}"

    return strategies, None


def _log_simulate_summary(result: Any) -> None:
    """Log a summary table for a completed simulation run."""
    total_return = (result.final_equity / result.initial_capital - 1.0) * 100.0
    sharpe = result.metrics.get("sharpe", float("nan"))
    max_dd = result.metrics.get("max_drawdown", float("nan"))
    logger.info(
        "Simulation complete | label=%s | trades=%d | return=%.2f%% | sharpe=%.3f | max_dd=%.2f%% | equity=%.2f",
        result.label or result.run_id[:8],
        result.num_trades,
        total_return,
        sharpe,
        max_dd * 100.0 if not math.isnan(max_dd) else float("nan"),
        result.final_equity,
        extra=_DOMAIN,
    )
    for assumption in result.assumptions:
        logger.info("%s", assumption, extra=_DOMAIN)

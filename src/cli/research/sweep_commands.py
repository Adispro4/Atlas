"""Sweep, pipeline, and ad-hoc backtest CLI commands.

Extracted from commands.py during C-24 (CLI decomposition).
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.cli.shared import (
    _DOMAIN,
    _auto_evaluate_after_sweep,
    _auto_report_after_sweep,
    _build_pipeline,
    _compute_default_sweep_dates,
    _parse_date,
    _print_pipeline_summary,
    _validate_bar_size,
)
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.data.historical.models import ContractSpec, EquitySpec
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

    from src.backtest.adhoc_builder import AdhocBacktestResult
    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)


def _cmd_sweep(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the sweep subcommand.

    Runs a vectorbt parameter sweep for the specified strategy across symbols.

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
    from src.backtest.parameter_sweep import load_sweep_config
    from src.backtest.vectorbt_screener import SweepEngine
    from src.core.errors import SweepConfigurationError, SweepExecutionError
    from src.data.historical.download_service import StandaloneDownloadService
    from src.strategy.validation_gate import validate_strategy_module

    # Validate bar size
    _validate_bar_size(args.bar_size)

    # Parse optional date range — apply intelligent defaults if not provided
    user_specified_start = args.start is not None
    user_specified_end = args.end is not None

    if not user_specified_start or not user_specified_end:
        default_start, default_end = _compute_default_sweep_dates()

    start_str = args.start if user_specified_start else default_start
    end_str = args.end if user_specified_end else default_end

    start_date = _parse_date(start_str, "--start")
    end_date = _parse_date(end_str, "--end")

    # Log the resolved date range with source annotation
    if user_specified_start and user_specified_end:
        date_source = "user-specified"
    elif not user_specified_start and not user_specified_end:
        date_source = "default"
    else:
        date_source = "partial-override"

    logger.info(
        "Sweep date range: %s to %s (%s)",
        start_str,
        end_str,
        date_source,
        extra=_DOMAIN,
    )

    # Validate start < end
    if start_date >= end_date:
        logger.error("Start date %s must be before end date %s", start_str, end_str, extra=_DOMAIN)
        return 1

    # Resolve strategy file
    strategy_path = Path("src") / "strategy" / "implementations" / f"{args.strategy}.py"
    if not strategy_path.exists():
        logger.error("Strategy file not found: %s", strategy_path, extra=_DOMAIN)
        return 1

    # Validate strategy via VG-01 to VG-05
    vg_result = validate_strategy_module(strategy_path)
    if not vg_result.is_valid:
        logger.error(
            "Strategy '%s' failed validation gate: %d violation(s)",
            args.strategy,
            len(vg_result.violations),
            extra=_DOMAIN,
        )
        for v in vg_result.violations:
            logger.error("  [%s] %s: %s", v.severity, v.category, v.description, extra=_DOMAIN)
        return 1

    # Load sweep config
    sweep_config_path = Path(args.config_override) if args.config_override else Path("research/sweep_config.yaml")
    if not sweep_config_path.exists():
        logger.error("Sweep config file not found: %s", sweep_config_path, extra=_DOMAIN)
        return 1

    try:
        sweep_config = load_sweep_config(sweep_config_path)
    except SweepConfigurationError as exc:
        logger.error("Sweep config error: %s", exc.message, extra=_DOMAIN)
        return 1

    # Parse symbols
    try:
        symbols = StandaloneDownloadService.validate_symbols(args.symbols)
    except ValueError as exc:
        logger.error("Symbol validation failed: %s", exc, extra=_DOMAIN)
        return 1

    # Resolve storage and construct ParquetStore
    storage_root = Path(config.storage.historical_data_path).resolve()
    store = ParquetStore(storage_root)

    # Import strategy class dynamically (already validated above)
    from src.strategy.validation_gate import load_strategy_class

    try:
        strategy_class = load_strategy_class(strategy_path)
    except (FileNotFoundError, ImportError, TypeError) as exc:
        logger.error("Failed to load strategy module: %s", exc, extra=_DOMAIN)
        return 1

    # Auto-download if requested
    if args.auto_download:
        logger.info("Auto-download requested — checking data availability", extra=_DOMAIN)
        # Attempt download for missing data
        try:
            _auto_download_for_sweep(symbols, args.sec_type, args.bar_size, start_date, end_date, config)
        except IBKRConnectionError as exc:
            logger.error("Auto-download failed — no TWS connection: %s", exc.message, extra=_DOMAIN)
            return 1

    # Construct and run sweep engine
    engine = SweepEngine(system_config=config, sweep_config=sweep_config, parquet_store=store)

    try:
        logger.info(
            "Starting sweep: strategy=%s, symbols=%s, bar_size=%s, sec_type=%s",
            args.strategy,
            args.symbols,
            args.bar_size,
            args.sec_type,
            extra=_DOMAIN,
        )
        results = engine.run_sweep(
            strategy_class=strategy_class,
            symbols=symbols,
            bar_size=args.bar_size,
            sec_type=args.sec_type,
            start_date=start_date,
            end_date=end_date,
            verbose=args.verbose,
        )
    except SweepConfigurationError as exc:
        logger.error("Sweep configuration error: %s", exc.message, extra=_DOMAIN)
        return 1
    except SweepExecutionError as exc:
        logger.error("Sweep execution error: %s", exc.message, extra=_DOMAIN)
        return 1

    logger.info("Sweep produced %d output file(s)", len(results), extra=_DOMAIN)
    for symbol, path in results.items():
        logger.info("  %s → %s", symbol, path, extra=_DOMAIN)

    # Auto-evaluate after successful sweep (non-blocking post-hook)
    _auto_evaluate_after_sweep(results, config)

    # Auto-report after successful sweep (non-blocking post-hook)
    _auto_report_after_sweep(results, config)

    return 0


def _auto_download_for_sweep(
    symbols: list[str],
    sec_type: str,
    bar_size: str,
    start_date: datetime | None,
    end_date: datetime | None,
    config: SystemConfig,
) -> None:
    """Blocking pre-hook: download missing data via StandaloneDownloadService.

    Only called when --auto-download flag is set.
    Raises IBKRConnectionError if TWS is unavailable.
    """
    from src.data.historical.download_service import StandaloneDownloadService

    storage_root = Path(config.storage.historical_data_path).resolve()
    metadata_db_path = storage_root / "metadata.sqlite"
    live_state_db_path = Path(config.storage.live_state_db).resolve()

    # Determine date range
    effective_start = start_date if start_date else datetime(2020, 1, 1, tzinfo=UTC)
    effective_end = end_date if end_date else datetime.now(tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    specs: list[ContractSpec] = [
        EquitySpec(
            sec_type="STK",
            symbol=sym,
            exchange="SMART",
            primary_exchange="SMART",
            currency="USD",
        )
        for sym in symbols
    ]

    request_id_dispenser = RequestIdDispenser(start_id=1000)
    service = StandaloneDownloadService(
        ibkr_config=config.ibkr,
        storage_root=storage_root,
        metadata_db_path=metadata_db_path,
        live_state_db_path=live_state_db_path,
        request_id_dispenser=request_id_dispenser,
    )

    service.run_batch(specs=specs, bar_size=bar_size, start_date=effective_start, end_date=effective_end)


def _cmd_pipeline(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the pipeline subcommand.

    Enforces "exactly one of (``--strategy`` + ``--symbols``) or ``--from-sweep``".
    Returns 0 on approved/screened_only/dry_run_passed/partial_success, 1 otherwise.
    """
    from src.backtest.pipeline import resolve_sweep_path
    from src.backtest.vectorbt_screener import SweepOutput
    from src.core.errors import PipelineError

    # Validate mutually exclusive args.
    has_strategy = args.strategy is not None and args.symbols is not None
    has_from_sweep = args.from_sweep is not None

    if has_strategy == has_from_sweep:
        logger.error(
            "Provide exactly one of (--strategy + --symbols) or --from-sweep, not both or neither.",
            extra=_DOMAIN,
        )
        return 1

    try:
        pipeline = _build_pipeline(args, config)
    except FileNotFoundError as exc:
        logger.error("Pipeline construction failed: %s", exc, extra=_DOMAIN)
        return 1
    except Exception as exc:
        logger.error("Pipeline construction failed: %s", exc, extra=_DOMAIN)
        return 1

    try:
        if has_from_sweep:
            # --from-sweep path: resolve, validate, load, dispatch.
            resolved_path = resolve_sweep_path(args.from_sweep, Path.cwd())
            raw_json = resolved_path.read_text(encoding="utf-8")
            sweep_output = SweepOutput.model_validate_json(raw_json)
            result = pipeline.run_from_sweep(
                sweep_output=sweep_output,
                initial_capital=args.initial_capital,
                top_n=args.top_n,
                skip_zipline=args.skip_zipline,
                with_sensitivity=args.with_sensitivity,
                source=args.source,
            )
        else:
            # --strategy + --symbols path: resolve class, dispatch.
            from src.strategy.validation_gate import load_strategy_class, validate_strategy_module

            strategy_path = Path("src") / "strategy" / "implementations" / f"{args.strategy}.py"
            if not strategy_path.exists():
                logger.error("Strategy file not found: %s", strategy_path, extra=_DOMAIN)
                return 1

            vg_result = validate_strategy_module(strategy_path)
            if not vg_result.is_valid:
                logger.error(
                    "Strategy '%s' failed validation gate: %d violation(s)",
                    args.strategy,
                    len(vg_result.violations),
                    extra=_DOMAIN,
                )
                for v in vg_result.violations:
                    logger.error("  [%s] %s: %s", v.severity, v.category, v.description, extra=_DOMAIN)
                return 1

            # Validation passed — load the class (module already imported by
            # validate_strategy_module → load_strategy_class, so this is a
            # near-zero-cost re-load from the import cache).
            try:
                strategy_class = load_strategy_class(strategy_path)
            except (FileNotFoundError, ImportError, TypeError) as exc:
                logger.error("Failed to load strategy module: %s", exc, extra=_DOMAIN)
                return 1

            # Parse dates.
            start_date = _parse_date(args.start, "--start") if args.start else None
            end_date = _parse_date(args.end, "--end") if args.end else None

            # Parse symbols.
            symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

            result = pipeline.run_full(
                strategy_class=strategy_class,
                symbols=symbols,
                bar_size=args.bar_size,
                sec_type=args.sec_type,
                start_date=start_date,
                end_date=end_date,
                initial_capital=args.initial_capital,
                top_n=args.top_n,
                skip_zipline=args.skip_zipline,
                dry_run=args.dry_run,
                with_sensitivity=args.with_sensitivity,
                source=args.source,
                execution_timing=args.execution_timing,
            )

    except PipelineError as exc:
        logger.error("Pipeline error: %s", exc.message, extra=_DOMAIN)
        return 1

    _print_pipeline_summary(result)

    success_statuses = {"approved", "screened_only", "dry_run_passed", "partial_success"}
    return 0 if result.status in success_statuses else 1


def _cmd_backtest(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the backtest subcommand (ad-hoc single-pass backtest).

    Parses YAML config, merges CLI overrides, runs backtest, prints summary.
    """
    from src.backtest.adhoc_builder import (
        AdhocBacktestRunner,
        generate_strategy_label,
        parse_adhoc_yaml,
    )
    from src.core.errors import AdhocBacktestError

    # Validate --config path
    config_path = Path(args.config)
    if not config_path.exists():
        logger.error("Config file not found: %s", config_path, extra=_DOMAIN)
        print(f"Error: Config file not found: {config_path}", file=sys.stderr)
        return 1

    if not config_path.is_file():
        logger.error("Config path is not a file: %s", config_path, extra=_DOMAIN)
        print(f"Error: Config path is not a regular file: {config_path}", file=sys.stderr)
        return 1

    if config_path.suffix.lower() not in (".yaml", ".yml"):
        logger.error("Config file must have .yaml or .yml extension: %s", config_path, extra=_DOMAIN)
        print(f"Error: Config file must have .yaml or .yml extension: {config_path}", file=sys.stderr)
        return 1

    # Parse YAML config
    try:
        adhoc_config = parse_adhoc_yaml(config_path)
    except (FileNotFoundError, AdhocBacktestError) as exc:
        logger.error("Failed to parse config: %s", exc, extra=_DOMAIN)
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    # Resolve symbols (CLI overrides YAML)
    if args.symbols is not None:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    elif adhoc_config.symbols is not None:
        symbols = adhoc_config.symbols
    else:
        logger.error("No symbols specified (neither CLI --symbols nor YAML symbols field)", extra=_DOMAIN)
        print("Error: No symbols specified. Use --symbols or include 'symbols' in YAML.", file=sys.stderr)
        return 1

    if not symbols:
        logger.error("Symbols list is empty after filtering", extra=_DOMAIN)
        print("Error: Symbols list is empty after filtering whitespace.", file=sys.stderr)
        return 1

    # Resolve bar_size (CLI overrides YAML)
    bar_size = args.bar_size or adhoc_config.bar_size or "5 mins"

    # Resolve sec_type (CLI overrides YAML)
    sec_type = args.sec_type or adhoc_config.sec_type

    # Resolve dates
    start_date = _parse_date(args.start, "--start") if args.start else None
    end_date = _parse_date(args.end, "--end") if args.end else None

    # Handle notes truncation
    notes = args.notes
    if notes is not None and len(notes) > 500:
        print(f"WARNING: --notes truncated from {len(notes)} to 500 characters", file=sys.stderr)
        notes = notes[:500]

    # Construct dependencies
    data_dir = Path(config.storage.historical_data_path).resolve()
    parquet_store = ParquetStore(storage_root=data_dir)
    db_path = Path(config.storage.strategy_registry_db).resolve()

    # Construct runner
    try:
        runner = AdhocBacktestRunner(
            system_config=config,
            parquet_store=parquet_store,
            db_path=db_path,
        )
    except Exception as exc:
        logger.error("Failed to construct AdhocBacktestRunner: %s", exc, extra=_DOMAIN)
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    # Execute
    try:
        results = runner.run(
            config=adhoc_config,
            symbols=symbols,
            bar_size=bar_size,
            sec_type=sec_type,
            start_date=start_date,
            end_date=end_date,
            oos_split=args.oos_split,
            notes=notes,
        )
    except AdhocBacktestError as exc:
        logger.error("Backtest failed: %s", exc, extra=_DOMAIN)
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    # Print summary table
    _print_backtest_summary(results)

    # Handle promotion
    if args.promote:
        strategy_label = generate_strategy_label(adhoc_config)
        try:
            generated_path = runner.promote_to_strategy(adhoc_config, strategy_label)
            print(f"\nStrategy promoted to: {generated_path}")
        except AdhocBacktestError as exc:
            logger.error("Promotion failed: %s", exc, extra=_DOMAIN)
            print(f"Error: Promotion failed: {exc}", file=sys.stderr)
            return 1

    return 0


def _print_backtest_summary(results: Sequence[AdhocBacktestResult]) -> None:
    """Print formatted summary table of backtest results."""
    # Header
    header = f"{'Symbol':<8} {'Return':>10} {'Sharpe':>8} {'MaxDD':>8} {'Trades':>7} {'WinRate':>8} {'PF':>7}"
    print("\n" + "=" * 65)
    print("AD-HOC BACKTEST RESULTS")
    print("=" * 65)
    print(header)
    print("-" * 65)

    for result in results:
        total_ret = f"{result.total_return * 100:.2f}%" if result.total_return is not None else "N/A"
        sharpe = f"{result.sharpe:.3f}" if result.sharpe is not None else "N/A"
        max_dd = f"{result.max_drawdown * 100:.2f}%" if result.max_drawdown is not None else "N/A"
        num_trades = str(result.num_trades)
        win_rate = result.metrics.get("win_rate")
        win_rate_str = f"{win_rate * 100:.1f}%" if win_rate is not None else "N/A"
        pf = result.metrics.get("profit_factor")
        pf_str = f"{pf:.2f}" if pf is not None else "N/A"

        print(
            f"{result.symbol:<8} {total_ret:>10} {sharpe:>8} {max_dd:>8} {num_trades:>7} {win_rate_str:>8} {pf_str:>7}"
        )

    print("-" * 65)

    # Print chart directory
    if results and results[0].chart_dir is not None:
        print(f"\nCharts saved to: {results[0].chart_dir.parent.parent}")
    print()

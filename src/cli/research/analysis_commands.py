"""Analysis CLI commands — evaluate, report, sensitivity, stress-test, correlation.

Extracted from commands.py during C-24 (CLI decomposition).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.cli.shared import (
    _CLI_UNSAFE_PATTERN_STR,
    _DOMAIN,
    _MAX_METRICS_COUNT,
    _MAX_NEIGHBORHOOD_PCT,
    _MIN_NEIGHBORHOOD_PCT,
    _STRATEGY_NAME_PATTERN,
    _SYMBOL_PATTERN,
    _fmt_float,
    _fmt_int,
    _fmt_pct,
    _parse_date,
    _parse_symbols_arg,
    _validate_bar_size,
)
from src.core.const import VALID_BAR_SIZES
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    import argparse
    from collections.abc import Mapping, Sequence

    from src.backtest.evaluation import BatchEvaluationResult, EvaluationResult
    from src.backtest.stress_test import StressTestResult
    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)


def _cmd_evaluate(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the evaluate subcommand.

    Evaluates a single strategy or all screened strategies via the evaluation
    pipeline. Prints a summary table and exits.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments (--strategy or --all-screened).
    config : SystemConfig
        Validated system configuration.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    from src.backtest.evaluation import EvaluationPipeline
    from src.core.errors import ConfigurationError, EvaluationError

    registry_db_path = Path(config.storage.strategy_registry_db)
    strategy_dir = Path("src") / "strategy" / "implementations"
    archive_dir = Path("src") / "strategy" / ".failed_strategies"

    # Validate strategy name if provided
    if args.strategy is not None and not re.fullmatch(_STRATEGY_NAME_PATTERN, args.strategy):
        logger.error(
            "Invalid strategy name: %r — must match %s",
            args.strategy,
            _STRATEGY_NAME_PATTERN,
            extra=_DOMAIN,
        )
        return 1

    # Initialize pipeline
    try:
        pipeline = EvaluationPipeline(
            config=config,
            registry_db_path=registry_db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )
    except ConfigurationError as exc:
        logger.error("Evaluation config error: %s", exc, extra=_DOMAIN)
        return 1
    except EvaluationError as exc:
        logger.error("Evaluation pipeline error: %s", exc, extra=_DOMAIN)
        return 1

    # Dispatch
    try:
        if args.all_screened:
            batch = pipeline.evaluate_all_screened()
            _print_batch_summary(batch)
        else:
            result = pipeline.evaluate_strategy(args.strategy)
            _print_single_result(result)
    except EvaluationError as exc:
        logger.error("Evaluation failed: %s", exc, extra=_DOMAIN)
        if exc.missing_metrics:
            logger.error("  Available metrics: %s", exc.available_metrics, extra=_DOMAIN)
            logger.error("  Missing metrics: %s", exc.missing_metrics, extra=_DOMAIN)
            logger.error(
                "  To regenerate: research.py sweep --strategy %s",
                exc.strategy_name or args.strategy,
                extra=_DOMAIN,
            )
        return 1

    return 0


def _print_batch_summary(batch: object) -> None:
    """Print evaluation batch summary to stdout."""
    b: BatchEvaluationResult = batch  # type: ignore[assignment]
    print(f"\n{'Strategy':<30} {'Decision':<10} {'Trigger':<20}")
    print("-" * 60)
    for r in b.results:
        trigger = r.discard_reason or ""
        print(f"{r.strategy_name:<30} {r.decision:<10} {trigger:<20}")
    print(f"\nTotal: {b.total_evaluated} evaluated, {b.total_passed} passed, {b.total_discarded} discarded")


def _print_single_result(result: object) -> None:
    """Print single evaluation result to stdout."""
    r: EvaluationResult = result  # type: ignore[assignment]
    print(f"\nStrategy: {r.strategy_name}")
    print(f"Decision: {r.decision}")
    if r.discard_reason:
        print(f"Trigger:  {r.discard_reason}")
    if r.nan_reason:
        print(f"NaN Reason: {r.nan_reason}")
    print(f"\n{'Evaluator':<25} {'Passed':<8} {'Value':<10} {'Threshold':<10}")
    print("-" * 53)
    for name, outcome in r.evaluator_results.items():
        val_str = f"{outcome.computed_value:.4f}" if outcome.computed_value is not None else "N/A"
        thr_str = f"{outcome.threshold:.4f}" if outcome.threshold is not None else "N/A"
        print(f"{name:<25} {'YES' if outcome.passed else 'NO':<8} {val_str:<10} {thr_str:<10}")


def _cmd_report(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the report subcommand.

    Generates a Markdown report from a stored SweepOutput JSON file.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments (--strategy, --symbol, --bar-size, --sec-type, --top-n).
    config : SystemConfig
        Validated system configuration.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    from src.backtest.reporting import ReportGenerator
    from src.backtest.vectorbt_screener import SweepOutput
    from src.core.errors import ReportingError

    unsafe_re = re.compile(_CLI_UNSAFE_PATTERN_STR)

    # Validate --strategy against unsafe characters
    if unsafe_re.search(args.strategy):
        logger.error(
            "Invalid --strategy value: %r contains unsafe characters (pattern: %s)",
            args.strategy,
            _CLI_UNSAFE_PATTERN_STR,
            extra=_DOMAIN,
        )
        return 1

    # Validate --symbol against unsafe characters
    if unsafe_re.search(args.symbol):
        logger.error(
            "Invalid --symbol value: %r contains unsafe characters (pattern: %s)",
            args.symbol,
            _CLI_UNSAFE_PATTERN_STR,
            extra=_DOMAIN,
        )
        return 1

    # Validate --top-n >= 1 if provided
    if args.top_n is not None and args.top_n < 1:
        logger.error("Invalid --top-n value: %d — must be >= 1", args.top_n, extra=_DOMAIN)
        return 1

    # Construct expected SweepOutput JSON path
    sweep_base = Path("research") / "optimized_params" / f"{args.strategy}_{args.sec_type}" / args.bar_size
    result_path = sweep_base / f"{args.symbol}.json"

    if not result_path.exists():
        logger.error("Sweep result not found: %s", result_path, extra=_DOMAIN)
        return 1

    # Load SweepOutput
    try:
        sweep_json = result_path.read_text(encoding="utf-8")
        sweep_output = SweepOutput.model_validate_json(sweep_json)
    except Exception as exc:
        logger.error("Failed to load sweep output: %s", exc, extra=_DOMAIN)
        return 1

    # Construct dependencies
    storage_root = Path(config.storage.historical_data_path).resolve()
    store = ParquetStore(storage_root)
    report_base_dir = Path("research/reports")

    # Generate report
    try:
        gen = ReportGenerator(parquet_store=store, report_base_dir=report_base_dir)
        output_dir = gen.generate(sweep_output, top_n=args.top_n)
        logger.info("Report generated: %s", output_dir, extra=_DOMAIN)
    except ReportingError as exc:
        logger.error("Report generation failed: %s", exc, extra=_DOMAIN)
        return 1

    return 0


def _cmd_sensitivity(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the sensitivity subcommand.

    Validates arguments, constructs SensitivityAnalyzer with injected
    dependencies, runs analyze(), logs summary, returns exit code.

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
    from src.backtest.metrics import MetricsCalculator
    from src.backtest.sensitivity import SensitivityAnalyzer
    from src.backtest.vectorbt_screener import VectorbtAdapter

    # ── Argument validation ───────────────────────────────────────────────────

    strategy_name: str = args.strategy
    if not re.match(_STRATEGY_NAME_PATTERN, strategy_name):
        logger.error(
            "Invalid --strategy '%s': must match pattern [a-z][a-z0-9_]*",
            strategy_name,
            extra=_DOMAIN,
        )
        return 1

    symbol: str = args.symbol
    if not _SYMBOL_PATTERN.match(symbol):
        logger.error(
            "Invalid --symbol '%s': must match pattern %s",
            symbol,
            _SYMBOL_PATTERN.pattern,
            extra=_DOMAIN,
        )
        return 1

    bar_size: str = args.bar_size
    if bar_size not in VALID_BAR_SIZES:
        logger.error(
            "Invalid --bar-size '%s': must be one of %s",
            bar_size,
            sorted(VALID_BAR_SIZES),
            extra=_DOMAIN,
        )
        return 1

    sec_type: str = args.sec_type
    # Already validated by argparse choices, but defensive check
    if sec_type not in {"STK", "FUT", "OPT", "CASH"}:
        logger.error("Invalid --sec-type '%s': must be STK, FUT, OPT, or CASH", sec_type, extra=_DOMAIN)
        return 1

    neighborhood_pct: int = args.neighborhood_pct
    if not (_MIN_NEIGHBORHOOD_PCT <= neighborhood_pct <= _MAX_NEIGHBORHOOD_PCT):
        logger.error(
            "Invalid --neighborhood-pct %d: must be in range %d-%d",
            neighborhood_pct,
            _MIN_NEIGHBORHOOD_PCT,
            _MAX_NEIGHBORHOOD_PCT,
            extra=_DOMAIN,
        )
        return 1

    cliff_threshold: float = args.cliff_threshold
    if cliff_threshold <= 0.0:
        logger.error(
            "Invalid --cliff-threshold %.4f: must be greater than 0.0",
            cliff_threshold,
            extra=_DOMAIN,
        )
        return 1

    corridor_floor: float = args.corridor_floor

    # Parse metrics list
    metrics_raw: str = args.metrics
    metrics = [m.strip() for m in metrics_raw.split(",") if m.strip()]
    if len(metrics) > _MAX_METRICS_COUNT:
        logger.error(
            "Too many metrics (%d): maximum allowed is %d",
            len(metrics),
            _MAX_METRICS_COUNT,
            extra=_DOMAIN,
        )
        return 1

    if not metrics:
        logger.error("No metrics specified — provide at least one via --metrics", extra=_DOMAIN)
        return 1

    rerun: bool = args.rerun
    heatmaps: bool | None = args.heatmaps  # None = auto

    # ── Construct dependencies and run analysis ───────────────────────────────

    parquet_store = ParquetStore(
        storage_root=Path(config.storage.historical_data_path).resolve(),
    )

    _eq_costs = config.backtest.transaction_costs.get("equities")
    vectorbt_adapter = VectorbtAdapter(
        slippage_bps=config.backtest.default_slippage_bps,
        commission_rate=_eq_costs.rate if _eq_costs is not None else 0.005,
        commission_minimum=_eq_costs.minimum if _eq_costs is not None else 1.0,
        commission_maximum_pct=_eq_costs.maximum_pct if _eq_costs is not None else 0.5,
        commission_model=_eq_costs.model if _eq_costs is not None else "per_share",
    )

    metrics_calculator = MetricsCalculator()

    analyzer = SensitivityAnalyzer(
        vectorbt_adapter=vectorbt_adapter,
        metrics_calculator=metrics_calculator,
        parquet_store=parquet_store,
    )

    try:
        result = analyzer.analyze(
            strategy_name=strategy_name,
            symbol=symbol,
            bar_size=bar_size,
            sec_type=sec_type,
            metrics=metrics,
            neighborhood_pct=neighborhood_pct,
            cliff_threshold=cliff_threshold,
            corridor_floor=corridor_floor,
            rerun=rerun,
            heatmaps=heatmaps,
        )
    except FileNotFoundError as exc:
        logger.error("Sensitivity analysis failed: %s", exc, extra=_DOMAIN)
        return 1
    except ValueError as exc:
        logger.error("Sensitivity analysis failed: %s", exc, extra=_DOMAIN)
        return 1
    except Exception as exc:
        logger.error("Unexpected error during sensitivity analysis: %s", exc, extra=_DOMAIN, exc_info=True)
        return 1

    # ── Log summary ───────────────────────────────────────────────────────────

    for ss in result.stability_scores:
        score_str = f"{ss.score:.4f}" if ss.score is not None else "None"
        logger.info(
            "Stability [%s]: score=%s, neighborhood=%d",
            ss.metric_name,
            score_str,
            ss.neighborhood_size,
            extra=_DOMAIN,
        )

    logger.info("Cliff-edges detected: %d", len(result.cliff_edges), extra=_DOMAIN)

    for c in result.corridors:
        logger.info(
            "Corridor [%s/%s]: [%.4f, %.4f] width=%.4f",
            c.metric_name,
            c.parameter_name,
            c.lower_bound,
            c.upper_bound,
            c.width,
            extra=_DOMAIN,
        )

    output_path = Path("research") / "sensitivity" / strategy_name / sec_type / bar_size / symbol
    logger.info("Results written to: %s", output_path, extra=_DOMAIN)

    return 0


def _cmd_stress_test(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the stress-test subcommand.

    Runs cross-dataset stress tests on evaluated strategies using the
    StressTestRunner. Supports ad-hoc scenarios, named scenarios,
    run-all-scenarios, and comparison display modes.

    Returns
    -------
    int
        Exit code: 0 for success, 1 for failure.
    """
    from src.backtest.stress_test import (
        StressScenario,
        StressTestRunner,
        validate_strategy_name,
    )
    from src.core.errors import DataNotAvailableError, StressTestError

    # Validate strategy name pattern BEFORE any DB access
    try:
        validate_strategy_name(args.strategy)
    except StressTestError as exc:
        logger.error("%s", exc.message, extra=_DOMAIN)
        return 1

    # Validate mutual exclusivity: --scenario | --start/--end | --compare | --run-all-scenarios
    mode_count = sum(
        [
            args.scenario is not None,
            args.start is not None or args.end is not None,
            args.compare,
            args.run_all_scenarios,
        ]
    )
    if mode_count > 1:
        logger.error(
            "Mutually exclusive: use ONE of --scenario, --start/--end, --compare, or --run-all-scenarios",
            extra=_DOMAIN,
        )
        return 1

    if mode_count == 0:
        logger.error(
            "Usage error: provide either --scenario <name>, --start/--end dates, --compare, or --run-all-scenarios",
            extra=_DOMAIN,
        )
        return 1

    # Resolve storage and construct dependencies
    storage_root = Path(config.storage.historical_data_path).resolve()
    store = ParquetStore(storage_root)
    registry_db_path = Path(config.storage.strategy_registry_db).resolve()

    try:
        runner = StressTestRunner(config, store, registry_db_path)
    except StressTestError as exc:
        logger.error("%s", exc.message, extra=_DOMAIN)
        return 1

    # --- COMPARE MODE ---
    if args.compare:
        results = runner.compare_results(
            strategy_name=args.strategy,
            symbols=_parse_symbols_arg(args.symbols) if args.symbols else None,
            scenario_names=[args.scenario] if args.scenario else None,
            limit=args.limit,
        )

        if not results:
            logger.info(
                "No stress test results found for '%s'. Run a stress test first.",
                args.strategy,
                extra=_DOMAIN,
            )
            return 0

        # Load original OOS metrics as baseline
        oos_metrics = runner._get_original_oos_metrics(args.strategy)

        _print_comparison_table(results, oos_metrics)
        return 0

    # --- RUN-ALL-SCENARIOS: early exit if no scenarios configured ---
    if args.run_all_scenarios:
        scenario_configs = config.stress_test.scenarios
        if not scenario_configs:
            logger.info(
                "No scenarios configured. Add scenarios to config.yaml under stress_test.scenarios.",
                extra=_DOMAIN,
            )
            return 0

        if len(scenario_configs) > 50:
            logger.error(
                "Scenario count (%d) exceeds maximum of 50.",
                len(scenario_configs),
                extra=_DOMAIN,
            )
            return 1

    # --- Resolve strategy class ---
    strategy_path = Path("src") / "strategy" / "implementations" / f"{args.strategy}.py"

    from src.strategy.validation_gate import load_strategy_class

    try:
        strategy_class = load_strategy_class(strategy_path)
    except (FileNotFoundError, ImportError, TypeError) as exc:
        logger.error("Failed to load strategy: %s", exc, extra=_DOMAIN)
        return 1

    # --- RUN-ALL-SCENARIOS MODE (scenarios already validated above) ---
    if args.run_all_scenarios:
        # Resolve symbols: --symbols flag or strategy's original
        symbols = _parse_symbols_arg(args.symbols) if args.symbols else None
        if not symbols:
            # Load original symbol from registry params
            try:
                _params, _orig_bar_size, _hash = runner._load_strategy_params(args.strategy)
            except StressTestError as exc:
                logger.error("%s", exc.message, extra=_DOMAIN)
                return 1
            symbols = ["AAPL"]  # Fallback — user should provide --symbols

        bar_size = args.bar_size if args.bar_size else None

        # Build scenarios from config x symbols
        scenarios: list[StressScenario] = []
        for sc in scenario_configs:
            start_date = _parse_date(sc.start, f"scenario '{sc.name}' start")
            end_date = _parse_date(sc.end, f"scenario '{sc.name}' end")
            scenarios.extend(
                StressScenario(
                    name=sc.name,
                    symbol=sym,
                    bar_size=bar_size or "5 mins",
                    sec_type=args.sec_type,
                    start_date=start_date,
                    end_date=end_date,
                )
                for sym in symbols
            )

        try:
            results = runner.run_scenarios(strategy_class, scenarios)
        except (StressTestError, DataNotAvailableError) as exc:
            logger.error("%s", getattr(exc, "message", str(exc)), extra=_DOMAIN)
            return 1

        _print_stress_test_summary(results)
        return 0

    # --- NAMED SCENARIO MODE ---
    if args.scenario:
        scenario_configs = config.stress_test.scenarios
        matching = [s for s in scenario_configs if s.name == args.scenario]
        if not matching:
            available_names = [s.name for s in scenario_configs]
            logger.error(
                "Scenario '%s' not found in config. Available: %s",
                args.scenario,
                available_names,
                extra=_DOMAIN,
            )
            return 1

        sc = matching[0]
        start_date = _parse_date(sc.start, f"scenario '{sc.name}' start")
        end_date = _parse_date(sc.end, f"scenario '{sc.name}' end")

        symbols = _parse_symbols_arg(args.symbols) if args.symbols else None
        if not symbols:
            try:
                _params, _orig_bar_size, _hash = runner._load_strategy_params(args.strategy)
            except StressTestError as exc:
                logger.error("%s", exc.message, extra=_DOMAIN)
                return 1
            symbols = ["AAPL"]  # Fallback

        bar_size = args.bar_size if args.bar_size else "5 mins"

        scenarios = [
            StressScenario(
                name=sc.name,
                symbol=sym,
                bar_size=bar_size,
                sec_type=args.sec_type,
                start_date=start_date,
                end_date=end_date,
            )
            for sym in symbols
        ]

        try:
            results = runner.run_scenarios(strategy_class, scenarios)
        except (StressTestError, DataNotAvailableError) as exc:
            logger.error("%s", getattr(exc, "message", str(exc)), extra=_DOMAIN)
            return 1

        _print_stress_test_summary(results)
        return 0

    # --- AD-HOC MODE (--start/--end) ---
    if args.start is None or args.end is None:
        logger.error(
            "Ad-hoc mode requires both --start and --end dates (YYYYMMDD).",
            extra=_DOMAIN,
        )
        return 1

    start_date = _parse_date(args.start, "--start")
    end_date = _parse_date(args.end, "--end")

    if start_date >= end_date:
        logger.error("Start date must be strictly before end date.", extra=_DOMAIN)
        return 1

    # Validate bar size if provided
    if args.bar_size:
        _validate_bar_size(args.bar_size)

    symbols = _parse_symbols_arg(args.symbols) if args.symbols else None
    if not symbols:
        try:
            _params, _orig_bar_size, _hash = runner._load_strategy_params(args.strategy)
        except StressTestError as exc:
            logger.error("%s", exc.message, extra=_DOMAIN)
            return 1
        symbols = ["AAPL"]  # Fallback

    bar_size = args.bar_size if args.bar_size else "5 mins"

    scenarios = [
        StressScenario(
            symbol=sym,
            bar_size=bar_size,
            sec_type=args.sec_type,
            start_date=start_date,
            end_date=end_date,
        )
        for sym in symbols
    ]

    try:
        results = runner.run_scenarios(strategy_class, scenarios)
    except (StressTestError, DataNotAvailableError) as exc:
        logger.error("%s", getattr(exc, "message", str(exc)), extra=_DOMAIN)
        return 1

    _print_stress_test_summary(results)
    return 0


def _print_stress_test_summary(results: Sequence[StressTestResult]) -> None:
    """Print progress summary table for completed stress tests."""
    print(f"\n{'=' * 80}")
    print(f"{'Strategy':<20} {'Symbol':<8} {'Scenario':<20} {'Sharpe':<8} {'MaxDD':<8} {'Trades':<7}")
    print(f"{'-' * 80}")
    for r in results:
        sharpe_str = f"{r.metrics.get('sharpe', 'N/A'):.2f}" if isinstance(r.metrics.get("sharpe"), float) else "N/A"
        maxdd_str = (
            f"{r.metrics.get('max_drawdown', 'N/A'):.2%}" if isinstance(r.metrics.get("max_drawdown"), float) else "N/A"
        )
        scenario_name = r.scenario_name or "ad-hoc"
        print(
            f"{r.strategy_name:<20} {r.symbol:<8} {scenario_name:<20} {sharpe_str:<8} {maxdd_str:<8} {r.num_trades:<7}"
        )
    print(f"{'=' * 80}\n")


def _print_comparison_table(results: Sequence[StressTestResult], oos_baseline: Mapping[str, float | None]) -> None:
    """Print formatted comparison table with original OOS as baseline."""
    header = (
        f"{'Scenario/Symbol':<25} {'Date Range':<25} {'Sharpe':<8} {'Sortino':<8} {'MaxDD':<8} "
        f"{'Calmar':<8} {'WinRate':<8} {'PF':<8} {'Trades':<7} {'Return':<8}"
    )
    print(f"\n{'=' * 120}")
    print(header)
    print(f"{'-' * 120}")

    # Print OOS baseline first if available
    if oos_baseline:
        sharpe = oos_baseline.get("sharpe")
        sortino = oos_baseline.get("sortino")
        maxdd = oos_baseline.get("max_drawdown")
        calmar = oos_baseline.get("calmar")
        win_rate = oos_baseline.get("win_rate")
        pf = oos_baseline.get("profit_factor")
        num_trades = oos_baseline.get("num_trades")
        total_ret = oos_baseline.get("total_return")

        print(
            f"{'Original OOS':<25} {'(baseline)':<25} "
            f"{_fmt_float(sharpe):<8} {_fmt_float(sortino):<8} "
            f"{_fmt_pct(maxdd):<8} {_fmt_float(calmar):<8} "
            f"{_fmt_pct(win_rate):<8} {_fmt_float(pf):<8} "
            f"{_fmt_int(num_trades):<7} {_fmt_pct(total_ret):<8}"
        )
        print(f"{'-' * 120}")

    # Print stress test results
    for r in results:
        scenario_label = f"{r.scenario_name or 'ad-hoc'}/{r.symbol}"
        date_range = f"{r.start_date}—{r.end_date}"

        sharpe = r.metrics.get("sharpe")
        sortino = r.metrics.get("sortino")
        maxdd = r.metrics.get("max_drawdown")
        calmar = r.metrics.get("calmar")
        win_rate = r.metrics.get("win_rate")
        pf = r.metrics.get("profit_factor")
        total_ret = r.metrics.get("total_return")

        print(
            f"{scenario_label:<25} {date_range:<25} "
            f"{_fmt_float(sharpe):<8} {_fmt_float(sortino):<8} "
            f"{_fmt_pct(maxdd):<8} {_fmt_float(calmar):<8} "
            f"{_fmt_pct(win_rate):<8} {_fmt_float(pf):<8} "
            f"{_fmt_int(r.num_trades):<7} {_fmt_pct(total_ret):<8}"
        )

    print(f"{'=' * 120}\n")


# _fmt_float, _fmt_pct, _fmt_int imported from src.cli.shared


def _cmd_correlation(args: argparse.Namespace, config: SystemConfig) -> int:
    """Handle the ``correlation`` subcommand."""
    from src.backtest.correlation import CorrelationAnalyzer
    from src.core.errors import CorrelationError

    # ── Validate inputs ───────────────────────────────────────────────────
    exit_code = _validate_correlation_args(args)
    if exit_code is not None:
        return exit_code

    strategy_name: str = args.strategy
    if not re.match(r"^[a-z][a-z0-9_]{0,63}$", strategy_name):
        logger.error(
            "Invalid strategy name '%s': must match [a-z][a-z0-9_]{0,63}",
            strategy_name,
            extra=_DOMAIN,
        )
        return 1

    _validate_bar_size(args.bar_size)

    mode_override: str | None = getattr(args, "mode", None)

    # ── Resolve date range and verify strategy exists ─────────────────────
    registry_db_path = Path(config.storage.strategy_registry_db).resolve()
    if not registry_db_path.exists():
        logger.error("Registry DB not found at %s", registry_db_path, extra=_DOMAIN)
        return 1

    resolved = _resolve_correlation_dates(args, registry_db_path, strategy_name)
    if resolved is None:
        return 1
    start_date, end_date = resolved

    # ── Construct analyzer ────────────────────────────────────────────────
    historical_data_path = Path(config.storage.historical_data_path).resolve()
    parquet_store = ParquetStore(storage_root=historical_data_path)

    try:
        analyzer = CorrelationAnalyzer(
            system_config=config,
            parquet_store=parquet_store,
            registry_db_path=registry_db_path,
        )
    except CorrelationError as exc:
        logger.error("Failed to initialize CorrelationAnalyzer: %s", exc, extra=_DOMAIN)
        return 1

    # ── Generate real equity curve (replaces placeholder) ───────────────
    equity_curve = _build_correlation_equity_curve(
        strategy_name=strategy_name,
        bar_size=args.bar_size,
        sec_type=getattr(args, "sec_type", "STK"),
        start_date=start_date,
        end_date=end_date,
        registry_db_path=registry_db_path,
        parquet_store=parquet_store,
        config=config,
    )
    if equity_curve is None:
        logger.error(
            "Could not produce an equity curve for '%s'. Ensure the strategy has been "
            "run through a parameter sweep and that Parquet data exists for the requested "
            "symbol/bar_size.",
            strategy_name,
            extra=_DOMAIN,
        )
        return 1

    # ── Run analysis based on flags ───────────────────────────────────────
    try:
        return _execute_correlation_analysis(
            analyzer, args, strategy_name, equity_curve, start_date, end_date, mode_override
        )
    except (CorrelationError, ValueError) as exc:
        logger.error("Correlation analysis failed: %s", exc, extra=_DOMAIN)
        return 1


def _build_correlation_equity_curve(
    strategy_name: str,
    bar_size: str,
    sec_type: str,
    start_date: datetime,
    end_date: datetime,
    registry_db_path: Path,
    parquet_store: ParquetStore,
    config: SystemConfig,
) -> object | None:
    """Produce a daily equity curve for correlation analysis.

    Strategy 1: Load cached daily curve from the ``equity_curves`` table in the
    registry DB (populated by prior correlation runs).

    Strategy 2: Run a single-pass VectorbtAdapter backtest using optimized
    parameters from the ``strategies`` table, against Parquet data.

    Returns a 1-D ``np.ndarray`` (float64, ≥2 values) on success, or ``None``
    if no data or parameters are available.
    """
    # Strategy 1: try cached curve
    cached = _load_cached_equity_curve(strategy_name, start_date, end_date, registry_db_path)
    if cached is not None:
        return cached

    # Strategy 2: run single-pass backtest
    logger.info("No cached equity curve — running single-pass backtest for '%s'", strategy_name, extra=_DOMAIN)
    params = _load_optimized_params(strategy_name, registry_db_path)
    if params is None:
        return None

    parameter_space = _resolve_parameter_space(strategy_name)
    if parameter_space is None:
        return None

    raw_equity = _run_single_pass_backtest(
        strategy_name,
        bar_size,
        sec_type,
        start_date,
        end_date,
        parquet_store,
        config,
        params,
        parameter_space,
    )
    if raw_equity is None:
        return None

    from src.backtest.correlation import _downsample_to_daily

    daily_equity = _downsample_to_daily(raw_equity, bar_size)

    if len(daily_equity) < 2:
        logger.error("Downsampled equity curve has fewer than 2 values", extra=_DOMAIN)
        return None

    logger.info(
        "Generated equity curve for '%s': %d daily values via single-pass backtest",
        strategy_name,
        len(daily_equity),
        extra=_DOMAIN,
    )
    return daily_equity


def _load_cached_equity_curve(
    strategy_name: str,
    start_date: datetime,
    end_date: datetime,
    registry_db_path: Path,
) -> object | None:
    """Load a cached equity curve from the ``equity_curves`` table.

    Returns a 1-D ``np.ndarray`` (float64) if a curve with ≥90% coverage
    exists, or ``None`` if unavailable.
    """
    import sqlite3

    import numpy as np
    import pandas as pd

    min_coverage = 0.90

    conn = sqlite3.connect(str(registry_db_path))
    try:
        rows = conn.execute(
            "SELECT portfolio_value FROM equity_curves "
            "WHERE strategy_name = ? AND date >= ? AND date <= ? "
            "ORDER BY date",
            (strategy_name, start_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d")),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []  # Table may not exist yet
    finally:
        conn.close()

    if not rows or len(rows) < 2:
        return None

    trading_days = pd.bdate_range(
        start=start_date.strftime("%Y-%m-%d"),
        end=end_date.strftime("%Y-%m-%d"),
    )
    coverage = len(rows) / max(1, len(trading_days))
    if coverage < min_coverage:
        return None

    logger.info(
        "Loaded cached equity curve for '%s' (%d days, %.0f%% coverage)",
        strategy_name,
        len(rows),
        coverage * 100,
        extra=_DOMAIN,
    )
    return np.array([r[0] for r in rows], dtype=np.float64)


def _load_optimized_params(
    strategy_name: str,
    registry_db_path: Path,
) -> dict[str, float] | None:
    """Load optimized parameters for a strategy from the registry DB."""
    import json
    import sqlite3

    conn = sqlite3.connect(str(registry_db_path))
    try:
        row = conn.execute(
            "SELECT optimized_parameters FROM strategies WHERE strategy_name = ?",
            (strategy_name,),
        ).fetchone()
    finally:
        conn.close()

    if row is None or row[0] is None:
        logger.error("No optimized parameters found for '%s' in registry", strategy_name, extra=_DOMAIN)
        return None

    try:
        return json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        logger.error("Invalid optimized_parameters JSON for '%s'", strategy_name, extra=_DOMAIN)
        return None


def _resolve_parameter_space(strategy_name: str) -> object | None:
    """Load the strategy class and extract its parameter_space."""
    strategy_path = Path("src") / "strategy" / "implementations" / f"{strategy_name}.py"
    if not strategy_path.exists():
        logger.error("Strategy file not found: %s", strategy_path, extra=_DOMAIN)
        return None

    from src.strategy.validation_gate import load_strategy_class

    try:
        strategy_class = load_strategy_class(strategy_path)
    except (FileNotFoundError, ImportError, TypeError) as exc:
        logger.error("Failed to load strategy class: %s", exc, extra=_DOMAIN)
        return None

    parameter_space = getattr(strategy_class, "parameter_space", None)
    if parameter_space is None:
        logger.error("Strategy '%s' has no parameter_space attribute", strategy_name, extra=_DOMAIN)
        return None

    from src.backtest.parameter_sweep import ParameterSpace

    if isinstance(parameter_space, dict):
        try:
            parameter_space = ParameterSpace.model_validate(parameter_space)
        except Exception as exc:
            logger.error("Failed to parse parameter_space for '%s': %s", strategy_name, exc, extra=_DOMAIN)
            return None

    return parameter_space


def _run_single_pass_backtest(
    strategy_name: str,
    bar_size: str,
    sec_type: str,
    start_date: datetime,
    end_date: datetime,
    parquet_store: ParquetStore,
    config: SystemConfig,
    parameters: dict[str, float],
    parameter_space: object,
) -> object | None:
    """Run a single-pass VectorbtAdapter backtest and return the raw equity curve.

    Returns a 1-D ``np.ndarray`` (float64) or ``None`` on failure.
    """
    import numpy as np
    import pandas as pd

    from src.backtest.vectorbt_screener import VectorbtAdapter

    # Load price data — discover symbol from ParquetStore
    available_symbols = parquet_store.list_symbols("STK", bar_size)
    if not available_symbols:
        logger.error("No STK data found in ParquetStore for bar_size '%s'", bar_size, extra=_DOMAIN)
        return None

    symbol = available_symbols[0]
    df = parquet_store.read(symbol=symbol, sec_type=sec_type, bar_size=bar_size)
    if df is None or df.empty:
        logger.error("No Parquet data for %s/%s/%s", symbol, sec_type, bar_size, extra=_DOMAIN)
        return None

    # Filter to date range
    start_ts = pd.Timestamp(start_date.replace(tzinfo=None))
    end_ts = pd.Timestamp(end_date.replace(tzinfo=None))
    if df.index.tz is not None:
        start_ts = start_ts.tz_localize(df.index.tz)
        end_ts = end_ts.tz_localize(df.index.tz)

    filtered = df.loc[(df.index >= start_ts) & (df.index <= end_ts)]
    if filtered.empty or len(filtered) < 2:
        logger.error("Insufficient data in date range for backtest", extra=_DOMAIN)
        return None

    price_data = {
        "open": filtered["open"].to_numpy(dtype=np.float64),
        "high": filtered["high"].to_numpy(dtype=np.float64),
        "low": filtered["low"].to_numpy(dtype=np.float64),
        "close": filtered["close"].to_numpy(dtype=np.float64),
        "volume": filtered["volume"].to_numpy(dtype=np.float64),
    }

    # Run VectorbtAdapter
    backtest_cfg = config.backtest
    cost_cfg = backtest_cfg.transaction_costs.get("equities", None)
    adapter = VectorbtAdapter(
        slippage_bps=float(backtest_cfg.default_slippage_bps),
        commission_rate=cost_cfg.rate if cost_cfg else 0.005,
        commission_minimum=cost_cfg.minimum if cost_cfg else 1.0,
        commission_maximum_pct=cost_cfg.maximum_pct if cost_cfg else 0.5,
        commission_model=cost_cfg.model if cost_cfg else "per_share",
    )

    try:
        equity_curves_2d, _, _ = adapter.execute_vectorized(
            price_data=price_data,
            param_grid=[parameters],
            indicators=parameter_space.indicators,
            entry_rule=parameter_space.entry_rule,
            exit_rule=parameter_space.exit_rule,
            short_entry_rule=parameter_space.short_entry_rule,
            short_exit_rule=parameter_space.short_exit_rule,
        )
    except Exception as exc:
        logger.error("VectorbtAdapter failed: %s", exc, extra=_DOMAIN)
        return None

    if equity_curves_2d.shape[1] == 0 or equity_curves_2d.shape[0] < 2:
        logger.error("Backtest produced insufficient equity curve", extra=_DOMAIN)
        return None

    return equity_curves_2d[:, 0].astype(np.float64)


def _validate_correlation_args(args: argparse.Namespace) -> int | None:
    """Validate mutually exclusive flags. Returns exit code on error, None on success."""
    if getattr(args, "compare_to", None) and getattr(args, "benchmarks_only", False):
        logger.error("--compare-to is incompatible with --benchmarks-only", extra=_DOMAIN)
        return 1

    mode_override: str | None = getattr(args, "mode", None)
    if mode_override is not None and mode_override not in ("oos", "full", "both"):
        logger.error("Invalid --mode '%s': must be one of oos, full, both", mode_override, extra=_DOMAIN)
        return 1

    return None


def _resolve_correlation_dates(
    args: argparse.Namespace,
    registry_db_path: Path,
    strategy_name: str,
) -> tuple[datetime, datetime] | None:
    """Resolve start/end dates from args or registry. Returns None on error."""
    import sqlite3

    start_date: datetime | None = _parse_date(args.start, "--start") if args.start else None
    end_date: datetime | None = _parse_date(args.end, "--end") if args.end else None

    if start_date is not None and end_date is not None and start_date >= end_date:
        logger.error("--start (%s) must be before --end (%s)", args.start, args.end, extra=_DOMAIN)
        return None

    # Verify strategy exists
    conn = sqlite3.connect(str(registry_db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT strategy_name FROM strategies WHERE strategy_name = ?",
            (strategy_name,),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        logger.error("Strategy '%s' not found in registry", strategy_name, extra=_DOMAIN)
        return None

    # Default dates if not provided
    if end_date is None:
        end_date = datetime.now(tz=UTC)
    if start_date is None:
        start_date = datetime(end_date.year - 3, end_date.month, end_date.day, tzinfo=UTC)

    return (start_date, end_date)


def _execute_correlation_analysis(
    analyzer: object,
    args: argparse.Namespace,
    strategy_name: str,
    equity_curve: object,
    start_date: datetime,
    end_date: datetime,
    mode_override: str | None,
) -> int:
    """Dispatch to the appropriate correlation method based on CLI flags."""
    if getattr(args, "benchmarks_only", False):
        result = analyzer.run_benchmark_correlation(  # type: ignore[attr-defined]
            equity_curve=equity_curve,
            period_start=start_date,
            period_end=end_date,
            strategy_name=strategy_name,
            mode=mode_override,
        )
        _print_benchmark_summary(result.correlations)
    elif getattr(args, "strategies_only", False):
        result = analyzer.run_strategy_correlation(  # type: ignore[attr-defined]
            strategy_name=strategy_name,
            equity_curve=equity_curve,
            period_start=start_date,
            period_end=end_date,
            mode=mode_override,
        )
        _print_strategy_summary(result.correlations)
    else:
        full_result = analyzer.run_full(  # type: ignore[attr-defined]
            strategy_name=strategy_name,
            equity_curve=equity_curve,
            period_start=start_date,
            period_end=end_date,
            mode=mode_override,
        )
        primary_bench = full_result.oos_benchmark_correlations or full_result.full_benchmark_correlations
        primary_strat = full_result.oos_strategy_correlations or full_result.full_strategy_correlations
        _print_benchmark_summary(primary_bench)
        _print_strategy_summary(primary_strat)

    return 0


def _print_benchmark_summary(correlations: list[object]) -> None:
    """Print benchmark correlation summary table to stdout."""
    from src.backtest.correlation import BenchmarkCorrelation

    logger.info("--- Benchmark Correlations ---", extra=_DOMAIN)
    for bc in correlations:
        if not isinstance(bc, BenchmarkCorrelation):
            continue
        r_str = f"{bc.correlation:.4f}" if bc.correlation is not None else "N/A"
        logger.info(
            "  %-20s %-8s  %s  %s",
            bc.benchmark_name,
            bc.benchmark_symbol,
            r_str,
            bc.interpretation,
            extra=_DOMAIN,
        )


def _print_strategy_summary(correlations: list[object]) -> None:
    """Print strategy correlation summary table to stdout."""
    from src.backtest.correlation import StrategyCorrelation

    logger.info("--- Strategy Correlations ---", extra=_DOMAIN)
    for sc in correlations:
        if not isinstance(sc, StrategyCorrelation):
            continue
        r_str = f"{sc.correlation:.4f}" if sc.correlation is not None else "N/A"
        classification = "neutral"
        if sc.is_redundant:
            classification = "redundant"
        elif sc.is_diversifying:
            classification = "diversifying"
        logger.info(
            "  %-30s %-12s %s  %s",
            sc.strategy_name,
            sc.status,
            r_str,
            classification,
            extra=_DOMAIN,
        )

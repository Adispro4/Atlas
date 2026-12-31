"""Research CLI dispatcher — parser construction, main() entry point, and
backward-compatible re-exports from domain command modules.

Decomposed from the original monolithic commands.py during C-24.
Each _cmd_* handler now lives in a domain-specific module under
``src/cli/research/`` (data_commands, sweep_commands, analysis_commands,
registry_commands, advanced_commands, universe_commands).

All public names are re-exported here so that existing imports of the form
``from src.cli.research.commands import _cmd_sweep`` continue to work.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# ── Re-exports: domain modules ────────────────────────────────────────────────
# Every _cmd_* function and public helper is re-exported here for backward
# compatibility.  Tests and other consumers that import from
# ``src.cli.research.commands`` will continue to resolve correctly.
from src.cli.research.advanced_commands import (
    _cmd_monte_carlo,
    _cmd_simulate,
    _cmd_trade_analysis,
    _cmd_walk_forward,
    _log_simulate_summary,
    _parse_simulate_config,
    _print_wfa_summary,
)
from src.cli.research.analysis_commands import (
    _build_correlation_equity_curve,
    _cmd_correlation,
    _cmd_evaluate,
    _cmd_report,
    _cmd_sensitivity,
    _cmd_stress_test,
    _execute_correlation_analysis,
    _load_cached_equity_curve,
    _load_optimized_params,
    _print_batch_summary,
    _print_benchmark_summary,
    _print_comparison_table,
    _print_single_result,
    _print_strategy_summary,
    _print_stress_test_summary,
    _resolve_correlation_dates,
    _resolve_parameter_space,
    _run_single_pass_backtest,
    _validate_correlation_args,
)
from src.cli.research.data_commands import (
    _PARQUET_SEC_TYPE_PRIORITY,
    _cmd_accept_jump,
    _cmd_download,
    _cmd_normalize,
    _cmd_rates,
    _cmd_reconcile_metadata,
    _cmd_update,
    _load_and_filter_tracked_contracts,
    _resolve_universe_symbols,
    _update_contract_group,
    _warn_metadata_orphans,
)
from src.cli.research.define_commands import (
    _cmd_components,
    _cmd_define,
    _cmd_preview,
    add_define_arguments,
    add_preview_arguments,
)
from src.cli.research.import_commands import (
    _cmd_compare_providers,
    _cmd_ingest,
    add_compare_arguments,
    add_ingest_arguments,
)
from src.cli.research.registry_commands import (
    _cmd_set_timing,
)
from src.cli.research.release_commands import (
    _cmd_go_live,
    _cmd_promote,
    _cmd_recheck,
    _cmd_retire,
)
from src.cli.research.run_commands import (
    _cmd_reference,
    _cmd_runs,
    add_reference_arguments,
    add_runs_arguments,
)
from src.cli.research.signal_commands import (
    _cmd_signal_differences,
    add_signal_arguments,
)
from src.cli.research.step_commands import (
    _cmd_cycle,
    _cmd_path,
    _cmd_period,
    _cmd_ranges,
    _cmd_step,
    _cmd_steps,
    add_cycle_arguments,
    add_path_arguments,
    add_period_arguments,
    add_ranges_arguments,
    add_step_arguments,
    add_steps_arguments,
)
from src.cli.research.strategy_backtest_commands import (
    _cmd_replay,
    _cmd_strategy_backtest,
)
from src.cli.research.sweep_commands import (
    _auto_download_for_sweep,
    _cmd_backtest,
    _cmd_pipeline,
    _cmd_sweep,
    _print_backtest_summary,
)
from src.cli.research.universe_commands import (
    _cmd_universe_backtest,
)

# Re-export the shared formatters so old ``from commands import _fmt_*`` works.
from src.cli.shared import _Default, _fmt_float, _fmt_int, _fmt_pct
from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path  # noqa: F401
from src.core.logging import configure_logging


logger = logging.getLogger(__name__)

__all__: list[str] = [
    "_PARQUET_SEC_TYPE_PRIORITY",
    "_auto_download_for_sweep",
    "_build_correlation_equity_curve",
    "_cmd_accept_jump",
    "_cmd_backtest",
    "_cmd_compare_providers",
    "_cmd_components",
    "_cmd_correlation",
    "_cmd_cycle",
    "_cmd_define",
    "_cmd_download",
    "_cmd_evaluate",
    "_cmd_go_live",
    "_cmd_ingest",
    "_cmd_monte_carlo",
    "_cmd_normalize",
    "_cmd_path",
    "_cmd_pipeline",
    "_cmd_preview",
    "_cmd_promote",
    "_cmd_rates",
    "_cmd_recheck",
    "_cmd_reconcile_metadata",
    "_cmd_replay",
    "_cmd_report",
    "_cmd_retire",
    "_cmd_sensitivity",
    "_cmd_set_timing",
    "_cmd_signal_differences",
    "_cmd_simulate",
    "_cmd_strategy_backtest",
    "_cmd_stress_test",
    "_cmd_sweep",
    "_cmd_trade_analysis",
    "_cmd_universe_backtest",
    "_cmd_update",
    "_cmd_walk_forward",
    "_execute_correlation_analysis",
    "_fmt_float",
    "_fmt_int",
    "_fmt_pct",
    "_load_and_filter_tracked_contracts",
    "_load_cached_equity_curve",
    "_load_optimized_params",
    "_log_simulate_summary",
    "_parse_simulate_config",
    "_print_backtest_summary",
    "_print_batch_summary",
    "_print_benchmark_summary",
    "_print_comparison_table",
    "_print_single_result",
    "_print_strategy_summary",
    "_print_stress_test_summary",
    "_print_wfa_summary",
    "_resolve_correlation_dates",
    "_resolve_parameter_space",
    "_resolve_universe_symbols",
    "_run_single_pass_backtest",
    "_update_contract_group",
    "_validate_correlation_args",
    "_warn_metadata_orphans",
    "main",
]


_OLDER_ENGINES = frozenset(
    {
        "backtest",
        "correlation",
        "evaluate",
        "monte-carlo",
        "pipeline",
        "report",
        "sensitivity",
        "simulate",
        "stress-test",
        "sweep",
        "trade-analysis",
        "universe-backtest",
        "walk-forward",
    }
)
"""Commands of the engines that came before the strategy backtest (R13)."""


# ── Argument Parser ───────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser with subcommands."""
    parser = argparse.ArgumentParser(
        prog="research",
        description="Research CLI — data downloads, backtesting, strategy generation.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Path to config.yaml (default: config/config.yaml)",
    )
    subparsers = parser.add_subparsers(dest="command")

    # --- download subcommand ---
    dl = subparsers.add_parser("download", help="Download historical data from IBKR")
    dl_source = dl.add_mutually_exclusive_group(required=True)
    dl_source.add_argument("--symbols", type=str, help="Comma-separated ticker symbols")
    dl_source.add_argument("--universe", type=str, help="Universe strategy name or 'all'")
    dl.add_argument("--bar-size", default="1 day", type=str, help="IBKR bar size (default: '1 day')")
    dl.add_argument("--start", required=True, type=str, help="Start date (YYYYMMDD)")
    dl.add_argument("--end", default=None, type=str, help="End date (YYYYMMDD, default: today)")
    dl.add_argument("--sec-type", default="STK", choices=["STK", "OPT", "FUT"], help="Security type (default: STK)")
    dl.add_argument("--exchange", default=_Default("SMART"), help="Exchange (default: that of the listing, else SMART)")
    dl.add_argument("--currency", default=_Default("USD"), help="Currency (default: that of the listing, else USD)")

    # --- rates subcommand ---
    rates = subparsers.add_parser("rates", help="Download daily exchange rates from IBKR and keep them up to date")
    rates.add_argument("--pair", default="GBP.USD", type=str, help="Currency pair as IBKR names it (default: GBP.USD)")
    rates.add_argument("--start", default="20100101", type=str, help="Start date (YYYYMMDD, default: 20100101)")

    # --- accept-jump subcommand ---
    jump = subparsers.add_parser(
        "accept-jump", help="Mark a large price move as real, so that strategies no longer skip the day after it"
    )
    jump.add_argument("symbol", type=str.upper, help="Symbol as it is traded")
    jump.add_argument("day", type=str, help="Day of the move (YYYYMMDD)")
    jump.add_argument("--withdraw", action="store_true", help="Take the mark back")

    # --- update subcommand ---
    up = subparsers.add_parser("update", help="Update all previously downloaded symbols to today")
    up.add_argument(
        "--bar-size",
        default=None,
        type=str,
        help="Only update contracts with this bar size (default: all tracked bar sizes)",
    )
    up.add_argument(
        "--sec-type",
        default=None,
        choices=["STK", "OPT", "FUT"],
        help="Only update contracts with this security type (default: all tracked sec types)",
    )
    up.add_argument(
        "--symbols",
        default=None,
        type=str,
        help="Only update these symbols (comma-separated, default: all tracked symbols)",
    )
    up.add_argument(
        "--universe",
        default=None,
        type=str,
        help="Universe strategy name or 'all' — mutually exclusive with --symbols",
    )

    # --- sweep subcommand ---
    sw = subparsers.add_parser("sweep", help="Run vectorbt parameter sweep for a strategy")
    sw.add_argument(
        "--strategy",
        required=True,
        type=str,
        help="Name of a built strategy, or of a file in src/strategy/implementations/",
    )
    sw.add_argument("--symbols", required=True, type=str, help="Comma-separated ticker symbols")
    sw.add_argument("--bar-size", default="5 mins", type=str, help="IBKR bar size (default: '5 mins')")
    sw.add_argument("--sec-type", default="STK", choices=["STK", "OPT", "FUT"], help="Security type (default: STK)")
    sw.add_argument("--start", default=None, type=str, help="Start date (YYYYMMDD, default: 3 years ago)")
    sw.add_argument("--end", default=None, type=str, help="End date (YYYYMMDD, default: last closed business day)")
    sw.add_argument("--config-override", default=None, type=str, help="Path to sweep_config.yaml override")
    sw.add_argument(
        "--auto-download", action="store_true", default=False, help="Auto-download missing data before sweep"
    )
    sw_mode = sw.add_mutually_exclusive_group()
    sw_mode.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Export full parameter grid results to CSV and log pruning summary",
    )
    sw_mode.add_argument(
        "--full-pipeline",
        action="store_true",
        default=False,
        help="Run the full pipeline instead of a standalone sweep (mutually exclusive with --verbose)",
    )

    # --- stubs for future subcommands ---
    subparsers.add_parser("generate", help="(stub) AI strategy generation")
    subparsers.add_parser("registry", help="(stub) Strategy registry queries")

    # --- evaluate subcommand ---
    ev = subparsers.add_parser("evaluate", help="Evaluate strategies via the evaluation pipeline")
    ev_group = ev.add_mutually_exclusive_group(required=True)
    ev_group.add_argument("--strategy", type=str, help="Strategy name to evaluate (from registry)")
    ev_group.add_argument("--all-screened", action="store_true", default=False, help="Evaluate all screened strategies")

    # --- sizing subcommand (deferred execution — Feature 3.4b) ---
    sz = subparsers.add_parser("sizing", help="Evaluate position sizing rules against a screened strategy")

    # --- report subcommand ---
    rp = subparsers.add_parser("report", help="Generate backtest report from sweep results")
    rp.add_argument("--strategy", required=True, type=str, help="Strategy name")
    rp.add_argument("--symbol", required=True, type=str, help="Symbol to report on")
    rp.add_argument("--bar-size", default="5 mins", type=str, help="IBKR bar size (default: '5 mins')")
    rp.add_argument("--sec-type", default="STK", choices=["STK", "OPT", "FUT"], help="Security type (default: STK)")
    rp.add_argument("--top-n", default=None, type=int, help="Limit report to top N candidates")
    sz.add_argument("--strategy", required=True, type=str, help="Strategy name (from strategy registry)")
    sz.add_argument(
        "--rules",
        required=True,
        type=str,
        help="Comma-separated sizing rules: fixed_fractional,atr_scaled,vol_targeting,kelly",
    )
    sz.add_argument("--symbols", required=True, type=str, help="Comma-separated ticker symbols")
    sz.add_argument("--bar-size", default="5 mins", type=str, help="IBKR bar size (default: '5 mins')")
    sz.add_argument(
        "--risk-pct", default=0.02, type=float, help="Risk percentage for fixed_fractional/atr_scaled (default: 0.02)"
    )
    sz.add_argument("--atr-period", default=14, type=int, help="ATR period for atr_scaled rule (default: 14)")
    sz.add_argument(
        "--atr-multiplier", default=2.0, type=float, help="ATR multiplier for atr_scaled rule (default: 2.0)"
    )
    sz.add_argument(
        "--target-vol", default=0.15, type=float, help="Target annualized vol for vol_targeting (default: 0.15)"
    )
    sz.add_argument("--lookback-days", default=20, type=int, help="Lookback days for vol_targeting (default: 20)")
    sz.add_argument("--kelly-fraction", default=0.25, type=float, help="Kelly fraction scaling (default: 0.25)")
    sz.add_argument(
        "--lookback-trades", default=20, type=int, help="Lookback trades for Kelly estimation (default: 20)"
    )
    sz.add_argument("--select", default=None, type=str, help="Auto-persist selected rule to registry DB")

    # --- normalize subcommand ---
    norm = subparsers.add_parser("normalize", help="Normalize stored data: detect gaps, insert placeholders")
    norm.add_argument("--symbols", required=True, type=str, help="Comma-separated ticker symbols")
    norm.add_argument("--bar-size", required=True, type=str, help="IBKR bar size (e.g. '5 mins', '1 day')")
    norm.add_argument("--sec-type", default="STK", choices=["STK", "OPT", "FUT"], help="Security type (default: STK)")
    norm.add_argument("--exchange", default="SMART", type=str, help="Exchange (default: SMART)")
    norm.add_argument("--currency", default="USD", type=str, help="Currency (default: USD)")
    norm.add_argument("--start", default=None, type=str, help="Optional start date filter (YYYYMMDD)")
    norm.add_argument("--end", default=None, type=str, help="Optional end date filter (YYYYMMDD)")

    # --- reconcile-metadata subcommand ---
    subparsers.add_parser(
        "reconcile-metadata",
        help="Reconcile metadata with Parquet files on disk (remove orphaned entries)",
    )

    # --- sensitivity subcommand ---
    sens = subparsers.add_parser("sensitivity", help="Run parameter sensitivity analysis on sweep results")
    sens.add_argument("--strategy", required=True, type=str, help="Strategy name (matching [a-z][a-z0-9_]*)")
    sens.add_argument("--symbol", required=True, type=str, help="Symbol (matching [A-Z0-9._]+)")
    sens.add_argument("--bar-size", required=True, type=str, help="IBKR bar size (e.g. '5 mins', '1 day')")
    sens.add_argument("--sec-type", required=True, choices=["STK", "FUT", "OPT", "CASH"], help="Security type")
    sens.add_argument(
        "--metrics",
        default="sharpe,max_drawdown",
        type=str,
        help="Comma-separated metric names to analyze (default: 'sharpe,max_drawdown', max 10)",
    )
    sens.add_argument("--neighborhood-pct", default=10, type=int, help="Neighborhood %% for stability (1-50)")
    sens.add_argument("--cliff-threshold", default=0.5, type=float, help="Gradient threshold for cliff detection")
    sens.add_argument("--corridor-floor", default=1.0, type=float, help="Metric floor for corridor identification")
    sens.add_argument("--rerun", action="store_true", default=False, help="Re-run sweep grid instead of reading CSV")
    sens.add_argument(
        "--heatmaps", action="store_true", default=None, help="Generate 2-D heatmaps (auto for 2+ params)"
    )

    # --- stress-test subcommand ---
    st_parser = subparsers.add_parser("stress-test", help="Run cross-dataset stress tests on evaluated strategies")
    st_parser.add_argument("--strategy", required=True, type=str, help="Strategy name from Registry DB")
    st_parser.add_argument("--symbols", default=None, type=str, help="Comma-separated symbols (default: original)")
    st_parser.add_argument("--bar-size", default=None, type=str, help="Bar size override (default: original)")
    st_parser.add_argument("--start", default=None, type=str, help="Start date YYYYMMDD (required for ad-hoc)")
    st_parser.add_argument("--end", default=None, type=str, help="End date YYYYMMDD (required for ad-hoc)")
    st_parser.add_argument("--scenario", default=None, type=str, help="Named scenario from config.yaml")
    st_parser.add_argument(
        "--run-all-scenarios", action="store_true", default=False, help="Run all configured scenarios"
    )
    st_parser.add_argument("--compare", action="store_true", default=False, help="Display comparison table")
    st_parser.add_argument("--sec-type", default="STK", type=str, help="Security type (default: STK)")
    st_parser.add_argument("--limit", default=100, type=int, help="Max results for --compare (default: 100)")

    # --- backtest subcommand (ad-hoc single-pass backtest) ---
    bt = subparsers.add_parser("backtest", help="Run ad-hoc single-pass backtest from YAML config")
    bt.add_argument("--config", required=True, type=str, help="Path to YAML config file (.yaml or .yml)")
    bt.add_argument("--symbols", default=None, type=str, help="Comma-separated symbols (overrides YAML)")
    bt.add_argument("--bar-size", default=None, type=str, help="IBKR bar size (overrides YAML)")
    bt.add_argument("--start", default=None, type=str, help="Start date YYYYMMDD (overrides YAML)")
    bt.add_argument("--end", default=None, type=str, help="End date YYYYMMDD (overrides YAML)")
    bt.add_argument(
        "--sec-type",
        default=None,
        type=str,
        choices=["STK", "FUT", "OPT", "CASH"],
        help="Security type (overrides YAML, default: STK)",
    )
    bt.add_argument("--oos-split", action="store_true", default=False, help="Apply IS/OOS temporal split")
    bt.add_argument("--notes", default=None, type=str, help="Optional text annotation (max 500 chars)")
    bt.add_argument("--promote", action="store_true", default=False, help="Promote to strategy file after backtest")

    # --- pipeline subcommand (end-to-end research pipeline) ---
    pl = subparsers.add_parser("pipeline", help="Run the end-to-end research pipeline")
    pl.add_argument("--strategy", default=None, type=str, help="Strategy name (file in src/strategy/implementations/)")
    pl.add_argument("--symbols", default=None, type=str, help="Comma-separated ticker symbols")
    pl.add_argument("--bar-size", default="5 mins", type=str, help="IBKR bar size (default: '5 mins')")
    pl.add_argument("--sec-type", default="STK", choices=["STK", "OPT", "FUT", "CASH"], help="Security type")
    pl.add_argument("--start", default=None, type=str, help="Start date YYYYMMDD")
    pl.add_argument("--end", default=None, type=str, help="End date YYYYMMDD")
    pl.add_argument("--top-n", default=None, type=int, help="Override sweep selection.top_n for this run")
    pl.add_argument("--from-sweep", default=None, type=str, help="Resume from a SweepOutput JSON inside research/")
    pl.add_argument("--skip-zipline", action="store_true", default=False, help="Sweep only, skip Zipline+evaluation")
    pl.add_argument("--dry-run", action="store_true", default=False, help="Validate inputs without running compute")
    pl.add_argument(
        "--with-sensitivity", action="store_true", default=False, help="Run sensitivity analysis on results"
    )
    pl.add_argument("--source", default="manual", choices=["manual", "agent"], help="Run provenance")
    pl.add_argument("--initial-capital", default=100_000.0, type=float, help="Initial capital (default: 100000)")
    pl.add_argument("--config-override", default=None, type=str, help="Path to sweep_config.yaml override")
    pl.add_argument(
        "--execution-timing",
        default=None,
        type=str.upper,
        choices=["NEXT_OPEN", "SAME_CLOSE"],
        help="Override execution timing for all strategies in this run (NEXT_OPEN or SAME_CLOSE)",
    )

    # --- correlation subcommand ---
    corr = subparsers.add_parser("correlation", help="Run correlation & portfolio fit analysis for a strategy")
    corr.add_argument("--strategy", required=True, type=str, help="Strategy name (from registry)")
    corr.add_argument("--symbols", required=True, type=str, help="Comma-separated ticker symbols")
    corr.add_argument("--bar-size", required=True, type=str, help="IBKR bar size (e.g. '5 mins', '1 day')")
    corr.add_argument("--start", default=None, type=str, help="Start date (YYYYMMDD, default: from registry)")
    corr.add_argument("--end", default=None, type=str, help="End date (YYYYMMDD, default: from registry)")
    corr_mode_group = corr.add_mutually_exclusive_group()
    corr_mode_group.add_argument(
        "--benchmarks-only", action="store_true", default=False, help="Run benchmark correlation only"
    )
    corr_mode_group.add_argument(
        "--strategies-only", action="store_true", default=False, help="Run strategy-to-strategy correlation only"
    )
    corr.add_argument("--compare-to", default=None, type=str, help="Comma-separated strategy names to compare against")
    corr.add_argument(
        "--mode",
        default=None,
        type=str,
        choices=["oos", "full", "both"],
        help="Correlation mode override (default: from config)",
    )

    # --- universe-backtest subcommand ---
    ub = subparsers.add_parser("universe-backtest", help="Run a universe strategy backtest simulation")
    ub.add_argument("--strategy", required=True, type=str, help="Path to strategy module (.py file)")
    ub.add_argument("--universe", required=True, type=str, help="Universe definition file (name or path)")
    ub.add_argument("--bar-size", default="1 day", type=str, help="Bar size (default: '1 day')")
    ub.add_argument("--start", default=None, type=str, help="Start date (YYYYMMDD, default: earliest data)")
    ub.add_argument("--end", default=None, type=str, help="End date (YYYYMMDD, default: latest data)")
    ub.add_argument("--sec-type", default="STK", type=str, help="Security type (default: STK)")
    ub.add_argument("--initial-capital", default=100_000.0, type=float, help="Initial capital (default: 100000)")
    ub.add_argument("--rebalance-cost", default=0.0, type=float, help="Fixed cost per rebalance (default: 0.0)")
    ub.add_argument("--register", action="store_true", default=False, help="Persist results to Strategy Registry")

    # --- components and define subcommands (built strategies) ---
    subparsers.add_parser("components", help="List what strategies can be built from, as JSON")
    add_define_arguments(subparsers.add_parser("define", help="Check, save, list, show or delete built strategies"))
    add_preview_arguments(subparsers.add_parser("preview", help="Show on which days the rules of a strategy were true"))

    # --- runs and reference subcommands (saved backtests) ---
    add_runs_arguments(subparsers.add_parser("runs", help="List, show and compare saved backtests, as JSON"))
    add_reference_arguments(subparsers.add_parser("reference", help="Keep reference runs and check what differs"))

    # --- signal-differences subcommand (two providers, one built strategy) ---
    add_signal_arguments(
        subparsers.add_parser("signal-differences", help="Show what a strategy decides differently on two providers")
    )

    # --- ranges, step, steps, cycle and period subcommands (research steps) ---
    add_ranges_arguments(subparsers.add_parser("ranges", help="List the numbers of a strategy that can be tried"))
    add_step_arguments(subparsers.add_parser("step", help="Search, walk forward or check a built strategy"))
    add_steps_arguments(subparsers.add_parser("steps", help="The saved steps of a strategy, as JSON"))
    add_cycle_arguments(subparsers.add_parser("cycle", help="Run the steps of research one after the other"))
    add_period_arguments(subparsers.add_parser("period", help="Set the first day that is kept aside"))

    add_path_arguments(subparsers.add_parser("path", help="Where each strategy stands from idea to live, as JSON"))

    # --- strategy-backtest subcommand ---
    sb = subparsers.add_parser("strategy-backtest", help="Backtest strategy classes by the rules of live trading")
    sb_what = sb.add_mutually_exclusive_group(required=True)
    sb_what.add_argument("--strategy", type=str, help="Strategy name (file in src/strategy/implementations/)")
    sb_what.add_argument("--request", type=str, help="JSON file with the request, for several strategies")
    sb.add_argument("--version", type=int, help="Version of a built strategy (default: the newest)")
    sb.add_argument("--symbol", type=str.upper, help="Symbol of a single-symbol strategy")
    sb.add_argument("--schedule", choices=["daily", "weekly"], help="When a single-symbol strategy runs")
    sb.add_argument(
        "--params", metavar="JSON", help="Parameters as a JSON object, or a file with one. The rest have their defaults"
    )
    sb.add_argument("--start", type=str, help="First day to trade (YYYYMMDD)")
    sb.add_argument("--end", type=str, help="Last day (YYYYMMDD, default: newest stored bar)")
    sb.add_argument("--initial-equity", type=float, help="In the base currency (default: risk.initial_equity)")
    sb.add_argument("--label", type=str, help="Name of the run")
    sb.add_argument("--created-by", type=str, help="Who asked for it (default: operator)")
    sb.add_argument("--batch", type=str, help="Name of the batch of ideas that it belongs to")
    sb.add_argument("--json", action="store_true", help="Write each event as one JSON object per line")
    sb.add_argument("--config", type=str, default=argparse.SUPPRESS, help="Path to config.yaml")

    # --- promote, recheck, replay, go-live and retire subcommands ---
    pr = subparsers.add_parser("promote", help="Let exactly what a strategy backtest tested trade on paper")
    pr.add_argument("--run", required=True, help="ID of the finished run")
    pr.add_argument("--strategy", required=True, help="Strategy of that run")
    pr.add_argument("--as", dest="release_name", help="Name under which it trades (default: the strategy's)")
    pr.add_argument("--primary-exchange", default="", help="Listing exchange, if IBKR finds several contracts")
    pr.add_argument("--note", help="Kept with the release")
    pr.add_argument("--dry-run", action="store_true", help="Only say what would happen, and write nothing")
    rc = subparsers.add_parser("recheck", help="Repeat the backtests of releases after a change of code or settings")
    rc.add_argument("names", nargs="*", metavar="NAME", help="Releases (default: all in use)")
    rc.add_argument("--dry-run", action="store_true", help="Only list which would open no positions, and why")
    rp = subparsers.add_parser("replay", help="Run a release over the days that it traded, to compare the two")
    rp.add_argument("name", metavar="NAME")
    rp.add_argument(
        "--start",
        default=None,
        metavar="YYYYMMDD",
        help="Begin later than its first day, with the position it had then",
    )
    rp.add_argument(
        "--only-newest",
        action="store_true",
        help="When it has finished, delete the earlier replays of the same release",
    )
    gl = subparsers.add_parser(
        "go-live",
        help="Use a release that was tested on paper in the live account, whose config --config names",
    )
    gl.add_argument("name", metavar="NAME")
    gl.add_argument("--release", dest="release_id", help="ID of the release on paper that is meant")
    gl.add_argument("--paper-config", default="config/config.yaml", help="Config of the paper account")
    gl.add_argument("--dashboard-db", default="data/dashboard.sqlite", help="Where the dashboard keeps its findings")
    gl.add_argument("--note", help="Kept with the release")
    gl.add_argument("--dry-run", action="store_true", help="Only say what is missing, and write nothing")
    rt = subparsers.add_parser("retire", help="Take a release out of use")
    rt.add_argument("name", metavar="NAME")
    rt.add_argument("--reason", default="retired by the operator")
    for command in (pr, rc, rp, gl, rt):
        command.add_argument("--json", action="store_true", help="Write one JSON object per line")
        command.add_argument("--config", type=str, default=argparse.SUPPRESS, help="Path to config.yaml")

    # --- monte-carlo subcommand ---
    mc = subparsers.add_parser("monte-carlo", help="Run Monte Carlo simulation on backtest trade data")
    mc.add_argument("--strategy", required=True, type=str, help="Strategy name from Registry DB")
    mc.add_argument(
        "--method",
        default="bootstrap",
        type=str,
        choices=["bootstrap", "permutation", "block_bootstrap", "parametric"],
        help="Resampling method (default: bootstrap)",
    )
    mc.add_argument("--n-iterations", default=1000, type=int, help="Number of MC iterations (default: 1000)")
    mc.add_argument("--initial-capital", default=100_000.0, type=float, help="Initial capital (default: 100000)")
    mc.add_argument(
        "--equity-mode",
        default="additive",
        type=str,
        choices=["additive", "multiplicative"],
        help="Equity reconstruction mode (default: additive)",
    )
    mc.add_argument(
        "--percentiles",
        default="5,25,50,75,95",
        type=str,
        help="Comma-separated percentiles (default: 5,25,50,75,95)",
    )
    mc.add_argument(
        "--ruin-thresholds",
        default="25,50,75",
        type=str,
        help="Comma-separated ruin threshold %%s (default: 25,50,75)",
    )
    mc.add_argument("--block-size", default=10, type=int, help="Block size for block_bootstrap (default: 10)")
    mc.add_argument(
        "--distribution",
        default="normal",
        type=str,
        choices=["normal", "student_t"],
        help="Distribution for parametric method (default: normal)",
    )
    mc.add_argument("--seed", default=None, type=int, help="Random seed for reproducibility")
    mc.add_argument("--bar-size", default=None, type=str, help="Bar size override (default: from registry)")
    mc.add_argument("--daily-equity-file", default=None, type=str, help="Path to daily equity file (one float/line)")
    mc.add_argument("--show-best-worst", default=5, type=int, help="Number of best/worst curves to highlight")
    mc.add_argument("--symbol", default=None, type=str, help="Symbol override (default: from pipeline history)")
    mc.add_argument("--sec-type", default="STK", type=str, help="Security type (default: STK)")

    # --- walk-forward subcommand ---
    wf = subparsers.add_parser("walk-forward", help="Run Walk-Forward Analysis (BT-08)")
    wf.add_argument("--strategy", required=True, type=str, help="Strategy name (matching [a-z][a-z0-9_]{0,63})")
    wf.add_argument("--symbols", required=True, type=str, help="Comma-separated symbols (max 50)")
    wf.add_argument("--bar-size", required=True, type=str, help="IBKR bar size (e.g. '5 mins')")
    wf.add_argument("--sec-type", default="STK", type=str, choices=["STK", "FUT", "OPT", "CASH"], help="Security type")
    wf.add_argument("--start", default=None, type=str, help="Start date YYYYMMDD")
    wf.add_argument("--end", default=None, type=str, help="End date YYYYMMDD")
    wf.add_argument("--mode", default="rolling", type=str, choices=["rolling", "anchored"], help="Window mode")
    wf.add_argument("--is-bars", default=None, type=int, help="IS window size in bars (mode a)")
    wf.add_argument("--oos-bars", default=None, type=int, help="OOS window size in bars (mode a)")
    wf.add_argument("--n-windows", default=None, type=int, help="Number of windows (mode b)")
    wf.add_argument("--is-ratio", default=None, type=float, help="IS fraction (mode c)")
    wf.add_argument("--oos-ratio", default=None, type=float, help="OOS fraction (modes b, c)")
    wf.add_argument("--metric", default="sharpe", type=str, help="Optimization metric (default: sharpe)")
    wf.add_argument("--wfe-threshold", default=0.5, type=float, help="WFE pass/fail threshold (default: 0.5)")
    wf.add_argument("--run-sensitivity", action="store_true", help="Enable post-WFA sensitivity pass")
    wf.add_argument("--export-json", action="store_true", help="Write JSON result file")

    # --- trade-analysis subcommand ---
    ta = subparsers.add_parser("trade-analysis", help="Run MAE/MFE trade analysis on backtest results")
    ta.add_argument("--strategy", required=True, type=str, help="Strategy name from Registry DB")
    ta.add_argument("--symbols", required=True, type=str, help="Comma-separated symbols")
    ta.add_argument("--bar-size", default="5 mins", type=str, help="IBKR bar size (default: '5 mins')")
    ta.add_argument("--sec-type", default="STK", type=str, choices=["STK", "FUT", "OPT", "CASH"], help="Security type")
    ta.add_argument("--start", default=None, type=str, help="Start date YYYYMMDD")
    ta.add_argument("--end", default=None, type=str, help="End date YYYYMMDD")
    ta.add_argument("--price-bar-size", default=None, type=str, help="Finer-resolution bar size for excursion")
    ta.add_argument(
        "--value-mode",
        default="percent_entry",
        type=str,
        choices=["dollar", "percent_entry", "percent_position"],
        help="Excursion value mode (default: percent_entry)",
    )
    ta.add_argument("--bins", default=30, type=int, help="Histogram bin count (2-200, default: 30)")
    ta.add_argument("--entry-factor", default=None, type=str, help="Indicator name for entry-factor tagging")
    ta.add_argument("--entry-factor-params", default=None, type=str, help="JSON string of indicator params")

    # --- simulate subcommand (portfolio simulator — Feature 9.7) ---
    sim = subparsers.add_parser("simulate", help="Run RealTest-style portfolio simulation from YAML config")
    sim.add_argument("--config", required=True, type=str, help="Path to YAML strategy config file")
    sim.add_argument("--symbols", required=True, type=str, help="Comma-separated ticker symbols")
    sim.add_argument("--bar-size", required=True, type=str, help="IBKR bar size (e.g. '5 mins', '1 day')")
    sim.add_argument("--sec-type", default="STK", type=str, choices=["STK", "FUT", "OPT", "CASH"], help="Security type")
    sim.add_argument("--start", default=None, type=str, help="Start date (YYYYMMDD)")
    sim.add_argument("--end", default=None, type=str, help="End date (YYYYMMDD)")
    sim.add_argument("--capital", default=100_000.0, type=float, help="Initial capital (default: 100000)")
    sim.add_argument("--label", default=None, type=str, help="Run label for identification")
    sim.add_argument("--max-positions", default=20, type=int, help="Maximum concurrent positions (default: 20)")
    sim.add_argument("--max-positions-per-strategy", default=None, type=int, help="Max positions per strategy")
    sim.add_argument("--max-position-pct", default=100.0, type=float, help="Max position size as %% of equity")

    # --- ingest and compare-providers (imported price files) ---
    add_ingest_arguments(subparsers.add_parser("ingest", help="Import prices from CSV, TSV, Excel or Parquet"))
    add_compare_arguments(subparsers.add_parser("compare-providers", help="Compare two providers' stored prices"))

    # --- set-timing subcommand (Feature 9.9) ---
    st_sub = subparsers.add_parser("set-timing", help="Set execution timing for a strategy in the registry")
    st_sub.add_argument("--strategy", required=True, type=str, help="Strategy name in registry")
    st_sub.add_argument(
        "--timing",
        required=True,
        type=str.upper,
        choices=["NEXT_OPEN", "SAME_CLOSE"],
        help="Execution timing (NEXT_OPEN or SAME_CLOSE)",
    )

    return parser


# ── Entry Point ───────────────────────────────────────────────────────────────


def main() -> None:
    """Entry point: parse args, validate config, dispatch subcommand."""
    parser = _build_parser()
    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    config_path = resolve_config_path(args.config)
    config = load_and_validate_config(config_path)

    # Configure logging after config loads
    log_dir = Path(config.storage.log_dir).resolve()
    configure_logging(
        log_dir=log_dir,
        level=config.logging.level,
        max_mb=config.logging.rotate_max_mb,
        retention_days=config.logging.retention_days,
        name="research",
        shared_name=True,
    )

    if args.command in _OLDER_ENGINES:
        logger.warning(
            "'%s' uses an older engine that does not follow the rules of live trading, so its results cannot be "
            "promoted",
            args.command,
            extra={"domain": "[SYSTEM.DATA]"},
        )

    if args.command == "download":
        sys.exit(_cmd_download(args, config))
    elif args.command == "accept-jump":
        sys.exit(_cmd_accept_jump(args, config))
    elif args.command == "rates":
        sys.exit(_cmd_rates(args, config))
    elif args.command == "update":
        sys.exit(_cmd_update(args, config))
    elif args.command == "normalize":
        sys.exit(_cmd_normalize(args, config))
    elif args.command == "reconcile-metadata":
        sys.exit(_cmd_reconcile_metadata(config))
    elif args.command == "sweep":
        if getattr(args, "full_pipeline", False):
            sys.exit(_cmd_pipeline(args, config))
        else:
            sys.exit(_cmd_sweep(args, config))
    elif args.command == "evaluate":
        sys.exit(_cmd_evaluate(args, config))
    elif args.command == "report":
        sys.exit(_cmd_report(args, config))
    elif args.command == "sizing":
        logger.info(
            "Subcommand 'sizing' is not yet implemented (deferred to Feature 3.4b). "
            "See: docs/position-sizing-evaluation.md",
            extra={"domain": "[SYSTEM.DATA]"},
        )
        sys.exit(0)
    elif args.command == "sensitivity":
        sys.exit(_cmd_sensitivity(args, config))
    elif args.command == "stress-test":
        sys.exit(_cmd_stress_test(args, config))
    elif args.command == "backtest":
        sys.exit(_cmd_backtest(args, config))
    elif args.command == "pipeline":
        sys.exit(_cmd_pipeline(args, config))
    elif args.command == "correlation":
        sys.exit(_cmd_correlation(args, config))
    elif args.command == "universe-backtest":
        sys.exit(_cmd_universe_backtest(args, config))
    elif args.command == "components":
        sys.exit(_cmd_components(args, config))
    elif args.command == "define":
        sys.exit(_cmd_define(args, config))
    elif args.command == "preview":
        sys.exit(_cmd_preview(args, config))
    elif args.command == "runs":
        sys.exit(_cmd_runs(args, config))
    elif args.command == "reference":
        sys.exit(_cmd_reference(args, config))
    elif args.command == "signal-differences":
        sys.exit(_cmd_signal_differences(args, config))
    elif args.command == "ranges":
        sys.exit(_cmd_ranges(args, config))
    elif args.command == "step":
        sys.exit(_cmd_step(args, config))
    elif args.command == "steps":
        sys.exit(_cmd_steps(args, config))
    elif args.command == "cycle":
        sys.exit(_cmd_cycle(args, config))
    elif args.command == "path":
        sys.exit(_cmd_path(args, config))
    elif args.command == "period":
        sys.exit(_cmd_period(args, config))
    elif args.command == "strategy-backtest":
        sys.exit(_cmd_strategy_backtest(args, config))
    elif args.command == "promote":
        sys.exit(_cmd_promote(args, config))
    elif args.command == "recheck":
        sys.exit(_cmd_recheck(args, config))
    elif args.command == "replay":
        sys.exit(_cmd_replay(args, config))
    elif args.command == "go-live":
        sys.exit(_cmd_go_live(args, config))
    elif args.command == "retire":
        sys.exit(_cmd_retire(args, config))
    elif args.command == "monte-carlo":
        sys.exit(_cmd_monte_carlo(args, config))
    elif args.command == "walk-forward":
        sys.exit(_cmd_walk_forward(args, config))
    elif args.command == "trade-analysis":
        sys.exit(_cmd_trade_analysis(args, config))
    elif args.command == "simulate":
        sys.exit(_cmd_simulate(args, config))
    elif args.command == "ingest":
        sys.exit(_cmd_ingest(args, config))
    elif args.command == "compare-providers":
        sys.exit(_cmd_compare_providers(args, config))
    elif args.command == "set-timing":
        sys.exit(_cmd_set_timing(args, config))
    else:
        logger.info(
            "Subcommand '%s' is not yet implemented.",
            args.command,
            extra={"domain": "[SYSTEM.DATA]"},
        )
        sys.exit(0)

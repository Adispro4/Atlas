"""Shared CLI utility functions used by both research.py and live.py.

This module contains the shared utility functions, constants, and helper
functions that were extracted from research.py during Feature 4.1 (Layer 0)
per spec_phase_issues #28. These functions are consumed by both entry points
and must not be duplicated.

Dependency constraints:
  - src/cli/ SHALL NOT import from src/gateway/ or src/execution/
    (architecture.md §4 dependency DAG compliant).
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.core.const import NAME_PATTERN as _STRATEGY_NAME_PATTERN  # noqa: F401 — re-exported via cli/__init__.py
from src.core.const import SYMBOL_PATTERN as _SYMBOL_PATTERN  # noqa: F401 — re-exported via cli/__init__.py
from src.core.const import VALID_BAR_SIZES
from src.core.logging import configure_logging  # re-exported for live.py


if TYPE_CHECKING:
    import argparse

    from src.backtest.pipeline import PipelineResult, ResearchPipeline
    from src.core.config import SystemConfig
    from src.data.historical.progress import ProgressEvent


logger = logging.getLogger(__name__)

__all__: list[str] = [
    "_Default",
    "_fmt_float",
    "_fmt_int",
    "_fmt_pct",
    "configure_logging",
]

# ── Module-level constants ────────────────────────────────────────────────────

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
"""Logging domain tag for CLI operations."""


class _Default(str):
    """The default of an option, so that a command can tell it from the same value given by hand."""


_CLI_UNSAFE_PATTERN_STR = r'[/\\<>:"|?*\x00]'
"""Filesystem safety pattern for CLI argument validation."""

_MAX_METRICS_COUNT = 10
"""Maximum number of metrics allowed in sensitivity analysis."""

_MIN_NEIGHBORHOOD_PCT = 1
"""Minimum neighborhood percentage for stability scoring."""

_MAX_NEIGHBORHOOD_PCT = 50
"""Maximum neighborhood percentage for stability scoring."""


# ── Shared utility functions ──────────────────────────────────────────────────


def _parse_date(date_str: str, label: str) -> datetime:
    """Parse a YYYYMMDD date string into a UTC datetime.

    Parameters
    ----------
    date_str : str
        Date string in YYYYMMDD format.
    label : str
        Human-readable label for error messages (e.g. "--start", "--end").

    Returns
    -------
    datetime
        Parsed datetime with UTC timezone.
    """
    if len(date_str) != 8 or not date_str.isdigit():  # noqa: PLR2004
        logger.error(
            "Invalid date format for %s: %r — expected YYYYMMDD (8 digits)",
            label,
            date_str,
            extra=_DOMAIN,
        )
        sys.exit(1)
    try:
        return datetime(
            int(date_str[:4]),
            int(date_str[4:6]),
            int(date_str[6:8]),
            tzinfo=UTC,
        )
    except ValueError as exc:
        logger.error(
            "Invalid calendar date for %s: %r — %s",
            label,
            date_str,
            exc,
            extra=_DOMAIN,
        )
        sys.exit(1)


def _validate_bar_size(bar_size: str) -> None:
    """Validate bar_size against VALID_BAR_SIZES. Exit 1 on failure."""
    if bar_size not in VALID_BAR_SIZES:
        logger.error(
            "Invalid bar size: %r — valid options: %s",
            bar_size,
            sorted(VALID_BAR_SIZES),
            extra=_DOMAIN,
        )
        sys.exit(1)


def _validate_sec_type(sec_type: str) -> None:
    """Validate sec_type. OPT/FUT raise 'not yet implemented' with exit 1."""
    if sec_type in ("OPT", "FUT"):
        logger.error(
            "Not yet implemented — use the programmatic API for options/futures downloads",
            extra=_DOMAIN,
        )
        sys.exit(1)


def _compute_default_sweep_dates() -> tuple[str, str]:
    """Compute intelligent default start and end dates for the sweep CLI.

    Returns
    -------
    tuple[str, str]
        (start_yyyymmdd, end_yyyymmdd) where:
        - start = 3 years (1095 days) before today
        - end = last closed business day (BDay subtraction skips weekends natively)
    """
    import pandas as pd
    from pandas.tseries.offsets import BDay

    today = pd.Timestamp.today().normalize()
    end_ts = today - BDay(1)
    start_ts = end_ts - pd.DateOffset(days=1095)

    return start_ts.strftime("%Y%m%d"), end_ts.strftime("%Y%m%d")


def _progress_callback(event: ProgressEvent) -> None:
    """Wire progress events to structured INFO logging."""
    logger.info(
        "Progress: [%s] symbol=%s completed=%d/%d bars=%d (%.1f%%)",
        event.event_type,
        event.symbol,
        event.symbols_completed,
        event.symbols_total,
        event.bars_downloaded,
        event.percentage,
        extra=_DOMAIN,
    )


def _parse_symbols_arg(symbols_str: str) -> list[str]:
    """Parse comma-separated symbols, stripping whitespace and empty tokens."""
    tokens = [s.strip() for s in symbols_str.split(",")]
    return [t for t in tokens if t]


def _auto_evaluate_after_sweep(results: dict[str, Path], config: SystemConfig) -> None:
    """Non-blocking post-hook: run evaluation pipeline on sweep results.

    Failures are logged but do NOT affect the sweep's exit code — the sweep
    already completed successfully. This is the lightweight fast-feedback path.
    """

    from src.backtest.evaluation import EvaluationPipeline
    from src.backtest.vectorbt_screener import SweepOutput

    if not results:
        return

    registry_db_path = Path(config.storage.strategy_registry_db)
    strategy_dir = Path("src") / "strategy" / "implementations"
    archive_dir = Path("src") / "strategy" / ".failed_strategies"

    try:
        pipeline = EvaluationPipeline(
            config=config,
            registry_db_path=registry_db_path,
            strategy_dir=strategy_dir,
            archive_dir=archive_dir,
        )
    except Exception as exc:
        logger.error(
            "Auto-evaluate: failed to initialize pipeline: %s — skipping evaluation",
            exc,
            extra=_DOMAIN,
        )
        return

    for symbol, result_path in results.items():
        try:
            sweep_json = result_path.read_text(encoding="utf-8")
            sweep_output = SweepOutput.model_validate_json(sweep_json)
            batch_result = pipeline.evaluate_sweep(sweep_output)
            logger.info(
                "Auto-evaluate [%s]: %d passed, %d discarded",
                symbol,
                batch_result.total_passed,
                batch_result.total_discarded,
                extra=_DOMAIN,
            )
        except Exception as exc:
            logger.error(
                "Auto-evaluate [%s]: evaluation failed: %s — skipping",
                symbol,
                exc,
                extra=_DOMAIN,
            )


def _auto_report_after_sweep(results: dict[str, Path], config: SystemConfig) -> None:
    """Non-blocking post-hook: generate report for each sweep result.

    Called after _auto_evaluate_after_sweep completes. Failures are logged
    as WARNING but do NOT affect the sweep's exit code.
    """
    from src.backtest.reporting import ReportGenerator
    from src.backtest.vectorbt_screener import SweepOutput

    if not results:
        return

    storage_root = Path(config.storage.historical_data_path).resolve()
    from src.data.historical.parquet_store import ParquetStore

    store = ParquetStore(storage_root)
    report_base_dir = Path("research/reports")

    for symbol, result_path in results.items():
        try:
            logger.info("Auto-report [%s]: generating report", symbol, extra=_DOMAIN)
            sweep_json = result_path.read_text(encoding="utf-8")
            sweep_output = SweepOutput.model_validate_json(sweep_json)
            gen = ReportGenerator(parquet_store=store, report_base_dir=report_base_dir)
            output_dir = gen.generate(sweep_output)
            logger.info("Auto-report [%s]: report written to %s", symbol, output_dir, extra=_DOMAIN)
        except Exception as exc:
            logger.warning(
                "Auto-report [%s]: report generation failed: %s — skipping",
                symbol,
                exc,
                extra=_DOMAIN,
            )


def _build_pipeline(
    args: argparse.Namespace,
    config: SystemConfig,
) -> ResearchPipeline:
    """Shared construction for ``pipeline`` and ``sweep --full-pipeline``."""
    from src.backtest.parameter_sweep import load_sweep_config
    from src.backtest.pipeline import ResearchPipeline
    from src.backtest.zipline_bundle_ingest import ZiplineBundleIngest
    from src.data.historical.parquet_store import ParquetStore

    storage_root = Path(config.storage.historical_data_path).resolve()
    store = ParquetStore(storage_root)

    sweep_config_path = Path(args.config_override) if args.config_override else Path("research/sweep_config.yaml")
    if not sweep_config_path.exists():
        msg = f"Sweep config file not found: {sweep_config_path}"
        raise FileNotFoundError(msg)

    sweep_config = load_sweep_config(sweep_config_path)
    bundle_ingest = ZiplineBundleIngest(
        parquet_store=store,
        project_root=Path.cwd(),
    )

    return ResearchPipeline(
        system_config=config,
        parquet_store=store,
        sweep_config=sweep_config,
        bundle_ingest=bundle_ingest,
    )


def _print_pipeline_summary(result: PipelineResult) -> None:
    """Structured stdout summary of a pipeline run result.

    The ONLY stdout writer for pipeline results. Contains the resolved status,
    formatted duration, and per-candidate table with winner metrics and
    discard reason.
    """

    print(f"\n{'=' * 60}")
    print(f"Pipeline: {result.strategy_name} | Status: {result.status}")
    print(f"Duration: {result.total_duration_seconds:.2f}s | Candidates: {len(result.candidate_results)}")

    if result.winner_symbol:
        print(f"Winner: {result.winner_symbol} (rank {result.winner_rank})")

    if result.discard_reason:
        print(f"Discard reason: {result.discard_reason}")

    if result.error_message:
        print(f"Error: {result.error_message}")

    if result.candidate_results:
        print(f"\n{'Symbol':<8} {'Rank':<6} {'Status':<14} {'Winner':<8}")
        print("-" * 36)
        for c in result.candidate_results:
            winner_mark = "*" if c.is_winner else ""
            print(f"{c.symbol:<8} {c.rank:<6} {c.status:<14} {winner_mark:<8}")

    print(f"\nSummary: {result.summary}")
    print(f"{'=' * 60}\n")


# ── Shared display formatters ─────────────────────────────────────────────────


def _fmt_float(val: float | None) -> str:
    """Format a float value for display, handling None."""
    if val is None:
        return "N/A"
    return f"{val:.4f}"


def _fmt_pct(val: float | None) -> str:
    """Format a percentage value for display, handling None."""
    if val is None:
        return "N/A"
    return f"{val:.2%}"


def _fmt_int(val: float | None) -> str:
    """Format an integer-like value for display, handling None."""
    if val is None:
        return "N/A"
    return str(int(val))

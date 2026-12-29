"""CLI infrastructure shared by research.py and live.py entry points.

Subpackages:
  cli.shared    — Shared utility functions (date parsing, validation, pipeline construction).
  cli.research  — Research-specific command handlers and argument parser.
"""

from src.cli.shared import (
    _DOMAIN,
    _MAX_METRICS_COUNT,
    _MAX_NEIGHBORHOOD_PCT,
    _MIN_NEIGHBORHOOD_PCT,
    _STRATEGY_NAME_PATTERN,
    _SYMBOL_PATTERN,
    _auto_evaluate_after_sweep,
    _auto_report_after_sweep,
    _build_pipeline,
    _compute_default_sweep_dates,
    _parse_date,
    _parse_symbols_arg,
    _print_pipeline_summary,
    _progress_callback,
    _validate_bar_size,
    _validate_sec_type,
)


__all__: list[str] = [
    "_DOMAIN",
    "_MAX_METRICS_COUNT",
    "_MAX_NEIGHBORHOOD_PCT",
    "_MIN_NEIGHBORHOOD_PCT",
    "_STRATEGY_NAME_PATTERN",
    "_SYMBOL_PATTERN",
    "_auto_evaluate_after_sweep",
    "_auto_report_after_sweep",
    "_build_pipeline",
    "_compute_default_sweep_dates",
    "_parse_date",
    "_parse_symbols_arg",
    "_print_pipeline_summary",
    "_progress_callback",
    "_validate_bar_size",
    "_validate_sec_type",
]

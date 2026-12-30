"""Research CLI command handlers and argument parser.

This package contains all _cmd_* handler functions, display helpers,
the argument parser builder (_build_parser), and main() — extracted
from research.py during Feature 4.1 (Layer 0) per spec_phase_issues #28.
Shared utilities are imported from src.cli.shared (not duplicated).

Domain modules (C-24 decomposition):
  - data_commands       — download, update, normalize, reconcile
  - import_commands     — ingest, compare-providers
  - define_commands     — components, define, preview (strategies built from components)
  - sweep_commands      — sweep, pipeline, backtest (ad-hoc)
  - analysis_commands   — evaluate, report, sensitivity, stress-test, correlation
  - registry_commands   — set-timing
  - advanced_commands   — monte-carlo, walk-forward, trade-analysis, simulate
  - universe_commands   — universe-backtest
"""

from src.cli.research.commands import (
    _build_parser,
    _cmd_backtest,
    _cmd_correlation,
    _cmd_download,
    _cmd_evaluate,
    _cmd_normalize,
    _cmd_pipeline,
    _cmd_report,
    _cmd_sensitivity,
    _cmd_stress_test,
    _cmd_sweep,
    _cmd_update,
    _execute_correlation_analysis,
    _validate_correlation_args,
    main,
)


__all__: list[str] = [
    "_build_parser",
    "_cmd_backtest",
    "_cmd_correlation",
    "_cmd_download",
    "_cmd_evaluate",
    "_cmd_normalize",
    "_cmd_pipeline",
    "_cmd_report",
    "_cmd_sensitivity",
    "_cmd_stress_test",
    "_cmd_sweep",
    "_cmd_update",
    "_execute_correlation_analysis",
    "_validate_correlation_args",
    "main",
]

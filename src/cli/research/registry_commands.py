"""Registry CLI commands — set-timing.

Extracted from commands.py during C-24 (CLI decomposition).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from src.cli.shared import (
    _DOMAIN,
)


if TYPE_CHECKING:
    import argparse

    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)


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

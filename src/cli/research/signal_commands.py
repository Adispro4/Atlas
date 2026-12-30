"""``research.py signal-differences``: what a strategy would have decided differently on another provider (R90)."""

from __future__ import annotations

import json
import sqlite3
import sys
from argparse import SUPPRESS
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.strategy_runs import load_symbols
from src.core.bar_checks import usable_bars
from src.core.definitions import DefinitionStore
from src.core.errors import StrategyBacktestError
from src.data.historical.providers import list_providers, provider_root
from src.strategy.building import check_draft
from src.strategy.signal_differences import signal_differences, symbols_of


if TYPE_CHECKING:
    import argparse

    import pandas as pd

    from src.core.config import SystemConfig
    from src.strategy.definition import StrategyDraft


__all__: list[str] = ["add_signal_arguments"]


def add_signal_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``signal-differences``."""
    parser.add_argument("name", metavar="NAME", help="A saved strategy")
    parser.add_argument("--version", type=int, help="Its version (default: the newest)")
    parser.add_argument("--providers", required=True, metavar="A,B", help="The two providers, such as ibkr,yahoo")
    parser.add_argument("--config", default=SUPPRESS, help="Path to config.yaml")


def _cmd_signal_differences(args: argparse.Namespace, config: SystemConfig) -> int:
    """Say on which days two providers' prices give other signals. Answers with one JSON object. 1 if it cannot."""
    try:
        answer = _differences(args.name, args.version, args.providers, config)
    except (ValueError, KeyError, OSError, sqlite3.Error, StrategyBacktestError) as exc:
        answer = _refused("", str(exc))
    sys.stdout.write(json.dumps(answer, allow_nan=False) + "\n")
    return 0 if answer["ok"] else 1


def _differences(name: str, version: int | None, providers: str, config: SystemConfig) -> dict[str, Any]:
    root = Path(config.storage.historical_data_path).resolve()
    chosen = [part.strip() for part in providers.split(",")]
    if len(chosen) != 2 or chosen[0] == chosen[1]:  # noqa: PLR2004
        return _refused("providers", "Give two different providers, such as ibkr,yahoo.")
    known = list_providers(root)
    if unknown := [provider for provider in chosen if provider not in known]:
        return _refused("providers", f"There are no prices of {unknown[0]}. There are: {', '.join(known)}.")

    stored = DefinitionStore(Path(config.storage.strategy_registry_db)).get(name, version)
    if stored is None:
        what = f"strategy {name}" if version is None else f"version {version} of {name}"
        return _refused("name" if version is None else "version", f"There is no {what}.")
    draft, problems = check_draft(
        {"definition": dict(stored.definition), "symbol": stored.symbol, "schedule": stored.schedule}
    )
    if draft is None:
        text = f"{problems[0]['field']}: {problems[0]['text']}"
        return _refused("name", f"Version {stored.version} of {name} can no longer be read. {text}")

    first, second = (_bars(draft, provider_root(root, provider)) for provider in chosen)
    answer = signal_differences(draft, (chosen[0], chosen[1]), first, second)
    return answer | {"name": stored.name, "version": stored.version} if answer["ok"] else answer


def _bars(draft: StrategyDraft, root: Path) -> dict[str, pd.DataFrame]:
    """The bars that a backtest on this provider would use: without placeholders, impossible bars and today's."""
    today = datetime.now(UTC).date()
    bars = {}
    for symbol, data in load_symbols(symbols_of(draft), root).items():
        usable = usable_bars(data.bars)
        bars[symbol] = usable[[stamp.date() < today for stamp in usable.index]]
    return bars


def _refused(field: str, text: str) -> dict[str, Any]:
    return {"ok": False, "problems": [{"field": field, "text": text}]}

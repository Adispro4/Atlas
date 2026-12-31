"""``research.py components`` and ``research.py define``: strategies built from components, by command (R104)."""

from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.strategy_runs import load_symbols
from src.core.bar_checks import usable_bars
from src.core.definitions import DefinitionStore, StoredDefinition
from src.core.errors import StrategyBacktestError
from src.core.releases import ReleaseError
from src.core.set_aside import SetAsideStore
from src.strategy.building import check_draft, preview, save_draft
from src.strategy.definition import RankedDefinition, components_schema


if TYPE_CHECKING:
    import argparse

    from src.core.config import SystemConfig
    from src.strategy.definition import StrategyDraft


__all__: list[str] = ["add_define_arguments", "add_preview_arguments"]

_IMPLEMENTATIONS = Path("src/strategy/implementations")


def add_define_arguments(parser: argparse.ArgumentParser) -> None:
    """The actions of ``define``."""
    actions = parser.add_subparsers(dest="action", required=True)
    for name, text in (
        ("check", "Check a strategy and describe it"),
        ("save", "Check it and save it as a new version"),
    ):
        action = actions.add_parser(name, help=text)
        action.add_argument("file", help="JSON file with the strategy, or - for the standard input")
    save = actions.choices["save"]
    save.add_argument("--copied-from", metavar="NAME", help="Strategy that this one started from")
    actions.add_parser("list", help="The newest version of each strategy")
    show = actions.add_parser("show", help="One strategy with all its versions")
    show.add_argument("name", metavar="NAME")
    delete = actions.add_parser("delete", help="Hide a strategy. Its versions, runs and releases stay")
    delete.add_argument("name", metavar="NAME")
    aside = actions.add_parser("set-aside", help="Set the newest version aside, so that it cannot be promoted")
    aside.add_argument("name", metavar="NAME")
    aside.add_argument("--reason", required=True, help="Why, kept with the version")
    aside.add_argument("--created-by", default="operator", help="Who asked for it (default: operator)")
    back = actions.add_parser("take-back", help="Undo set-aside for the newest version")
    back.add_argument("name", metavar="NAME")


def add_preview_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``preview``."""
    parser.add_argument("file", help="JSON file with the strategy, or - for the standard input")


def _cmd_preview(args: argparse.Namespace, config: SystemConfig) -> int:
    """Say on which days the rules of a strategy were true (R58). Answers with one JSON object. 1 if it cannot."""
    try:
        answer = _preview(args.file, config)
    except (ValueError, OSError, sqlite3.Error, StrategyBacktestError) as exc:
        answer = _refused(str(exc))
    _write(answer)
    return 0 if answer["ok"] else 1


def _preview(file: str, config: SystemConfig) -> dict[str, Any]:
    draft, answer = _checked(file)
    if draft is None:
        return answer
    definition = draft.definition
    if isinstance(definition, RankedDefinition):
        symbols = list(definition.symbols)
    else:
        symbols = [draft.symbol, *definition.other_symbols]

    # The bars of a backtest: read the same way, without placeholders, impossible bars and today's.
    root = Path(config.storage.historical_data_path).resolve()
    today = datetime.now(UTC).date()
    bars = {}
    for symbol, data in load_symbols(symbols, root).items():
        usable = usable_bars(data.bars)
        bars[symbol] = usable[[stamp.date() < today for stamp in usable.index]]
    if missing := [symbol for symbol, frame in bars.items() if frame.empty]:
        text = "There are no stored daily prices of {}. Download them on the Data page."
        return {"ok": False, "problems": [{"field": "symbol", "text": text.format(symbol)} for symbol in missing]}
    stored = {
        symbol: {
            "count": len(frame),
            "first": frame.index[0].date().isoformat(),
            "last": frame.index[-1].date().isoformat(),
        }
        for symbol, frame in bars.items()
    }
    return {"ok": True, "preview": preview(draft, bars), "bars": stored}


def _cmd_components(args: argparse.Namespace, config: SystemConfig) -> int:  # noqa: ARG001
    """List every component with its fields and limits, as JSON."""
    _write(components_schema())
    return 0


def _cmd_define(args: argparse.Namespace, config: SystemConfig) -> int:
    """Check, save, list, show, delete or set aside built strategies. Answers with one JSON object. 1 if refused."""
    actions = {"check": _check, "save": _save, "list": _list, "show": _show, "delete": _delete}
    database = Path(config.storage.strategy_registry_db)
    try:
        if args.action in ("set-aside", "take-back"):
            answer = _decide(args, database)
        else:
            answer = actions[args.action](args, DefinitionStore(database))
    except (ValueError, OSError, sqlite3.Error, ReleaseError) as exc:
        answer = _refused(str(exc))
    _write(answer)
    return 0 if answer["ok"] else 1


def _check(args: argparse.Namespace, store: DefinitionStore) -> dict[str, Any]:  # noqa: ARG001
    return _checked(args.file)[1]


def _save(args: argparse.Namespace, store: DefinitionStore) -> dict[str, Any]:
    draft, answer = _checked(args.file)
    if draft is None:
        return answer
    saved = save_draft(draft, store, implementations=_IMPLEMENTATIONS, copied_from=args.copied_from)
    return {**answer, "name": saved.name, "version": saved.version}


def _list(args: argparse.Namespace, store: DefinitionStore) -> dict[str, Any]:  # noqa: ARG001
    return {"ok": True, "strategies": [asdict(item) for item in store.newest()]}


def _show(args: argparse.Namespace, store: DefinitionStore) -> dict[str, Any]:
    versions = store.versions(args.name)
    if not versions:
        return _refused(f"there is no strategy {args.name}")
    return {"ok": True, "text": _describe(versions[0]), "versions": [asdict(item) for item in versions]}


def _delete(args: argparse.Namespace, store: DefinitionStore) -> dict[str, Any]:
    if not store.delete(args.name):
        return _refused(f"there is no strategy {args.name}")
    return {"ok": True, "name": args.name}


def _decide(args: argparse.Namespace, database: Path) -> dict[str, Any]:
    """Set the newest version aside, or take that back (R74)."""
    stored = DefinitionStore(database).get(args.name)
    if stored is None:
        return _refused(f"there is no strategy {args.name}")
    decisions = SetAsideStore(database)
    if args.action == "set-aside":
        decisions.add(args.name, stored.version, args.reason, created_by=args.created_by)
    else:
        decisions.take_back(args.name, stored.version)
    return {"ok": True, "name": args.name, "version": stored.version}


def _checked(file: str) -> tuple[StrategyDraft | None, dict[str, Any]]:
    """The strategy in *file*, or in the standard input for ``-``, and the answer about it."""
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    draft, problems = check_draft(json.loads(text))
    if draft is None:
        return None, {"ok": False, "problems": problems}
    return draft, {"ok": True, "text": draft.describe(), "bars_needed": draft.definition.bars_needed}


def _describe(item: StoredDefinition) -> list[str]:
    values = {"definition": item.definition, "symbol": item.symbol, "schedule": item.schedule}
    draft, problems = check_draft(values)
    if draft is None:
        return ["This version can no longer be read: " + "; ".join(f"{p['field']}: {p['text']}" for p in problems)]
    return draft.describe()


def _refused(text: str) -> dict[str, Any]:
    return {"ok": False, "problems": [{"field": "", "text": text}]}


def _write(values: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(values) + "\n")

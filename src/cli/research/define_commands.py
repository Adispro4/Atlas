"""``research.py components`` and ``research.py define``: strategies built from components, by command (R104)."""

from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.core.definitions import DefinitionStore, StoredDefinition
from src.strategy.building import check_draft, save_draft
from src.strategy.definition import components_schema


if TYPE_CHECKING:
    import argparse

    from src.core.config import SystemConfig
    from src.strategy.definition import StrategyDraft


__all__: list[str] = ["add_define_arguments"]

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


def _cmd_components(args: argparse.Namespace, config: SystemConfig) -> int:  # noqa: ARG001
    """List every component with its fields and limits, as JSON."""
    _write(components_schema())
    return 0


def _cmd_define(args: argparse.Namespace, config: SystemConfig) -> int:
    """Check, save, list, show or delete built strategies. Answers with one JSON object. 1 if it was refused."""
    actions = {"check": _check, "save": _save, "list": _list, "show": _show, "delete": _delete}
    try:
        answer = actions[args.action](args, DefinitionStore(Path(config.storage.strategy_registry_db)))
    except (ValueError, OSError, sqlite3.Error) as exc:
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

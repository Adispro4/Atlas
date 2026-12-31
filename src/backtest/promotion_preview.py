"""What a promotion would do, for the page and for ``research.py promote --dry-run``.

It writes nothing and does not repeat the backtest. What may be promoted is
decided by ``examine()`` of ``promotion.py``, which uses the checks of
``promote()``. This module only puts the facts in words.
"""

from __future__ import annotations

import ast
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.promotion import Stage, examine
from src.core.definitions import BUILT_FILES, DefinitionStore, StoredDefinition
from src.core.drift import limits_of
from src.core.releases import ReleaseError, ReleaseStore, what_is_open
from src.strategy.building import check_draft
from src.strategy.changes import changes_between
from src.strategy.components import AllOf, AnyOf, ConditionComponent
from src.strategy.ranges import numbers_of


if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.core.config import SystemConfig
    from src.core.drift import Expected
    from src.core.releases import Release, TestedForm
    from src.strategy.definition import StrategyDraft


__all__: list[str] = ["preview"]

_REPEATED = Stage("repeated", passed=False, value=None, mark="identical", text="done when you promote")
_SAME = "the same form"


def preview(config: SystemConfig, run_id: str, strategy: str, *, name: str | None = None) -> dict[str, Any]:
    """The answer of the dry run. Raises ``ReleaseError`` where ``promote()`` could not even start."""
    found = examine(config, run_id, strategy, name=name)
    form = found.form
    built = found.item.get("file") in BUILT_FILES
    draft = _draft_of(form) if form is not None and built else None
    version = found.item.get("version")
    repeated = asdict(_REPEATED) | {"passed": None}
    listed = found.name in config.execution.strategies
    return {
        "strategy": strategy,
        "version": version,
        "name": found.name,
        "run_id": run_id,
        "stages": [*(asdict(stage) for stage in found.stages), repeated],
        "can_promote": all(stage.passed for stage in found.stages),
        "description": [] if form is None else _description(form, draft),
        "idea": _idea(config, strategy, version),
        "conditions": None if draft is None else _conditions(draft.definition),
        "numbers": None if draft is None or form is None else len(numbers_of(dict(form.parameters))),
        "symbols": [] if form is None else list(form.symbols),
        "extra_symbols": [] if form is None else list(form.extra_symbols),
        "kind": None if form is None else form.kind,
        "schedule": None if form is None else form.schedule,
        "settings": [] if form is None else _settings(form),
        "problems": found.problems,
        "replaces": None if form is None else _replaces(config, found.name, form),
        "holds": _holds(config, found.name),
        "in_portfolio": {
            "listed": listed,
            "weight": config.capital.strategy_weights.get(found.name) if listed else None,
        },
        "drift": _drift(config, found.expected),
    }


def _drift(config: SystemConfig, expected: Expected | None) -> dict[str, Any] | None:
    """The falls at which the drift check speaks up. ``None`` if falls will not be judged."""
    if expected is None:
        return None
    look_share, act_share = config.drift.look_share, config.drift.act_share
    limits = limits_of(expected.returns, look_share, act_share)
    if limits is None:
        return None
    return {
        "look": limits.look,
        "act": limits.act,
        "days": len(expected.returns),
        "look_share": look_share,
        "act_share": act_share,
    }


# ── The strategy in words ────────────────────────────────────────────────


def _draft_of(form: TestedForm) -> StrategyDraft | None:
    """The definition of a built strategy. ``None`` if the classes no longer accept it."""
    single = form.kind == "single"
    draft, _problems = check_draft(
        {
            "definition": dict(form.parameters),
            "symbol": form.symbols[0] if single and form.symbols else "",
            "schedule": form.schedule if single else "daily",
        }
    )
    return draft


def _description(form: TestedForm, draft: StrategyDraft | None) -> list[str]:
    if draft is not None:
        return draft.describe()
    tree = ast.parse(form.source)
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    docstrings = [*(ast.get_docstring(node) for node in classes), ast.get_docstring(tree)]
    text = next((found for found in docstrings if found), None)
    if text is None:
        return ["It is written as code and has no description."]
    return [" ".join(part.split()) for part in text.split("\n\n") if part.strip()]


def _idea(config: SystemConfig, strategy: str, version: object) -> str | None:
    if not isinstance(version, int):
        return None
    stored = DefinitionStore(Path(config.storage.strategy_registry_db)).get(strategy, version)
    return None if stored is None else stored.idea or None


def _conditions(part: object) -> int:
    """How many conditions the rules have. Groups of conditions do not count, what is in them does."""
    if isinstance(part, tuple | list):
        return sum(_conditions(item) for item in part)
    fields = getattr(type(part), "model_fields", None)
    if fields is None:
        return 0
    own = int(isinstance(part, ConditionComponent) and not isinstance(part, AllOf | AnyOf))
    return own + sum(_conditions(getattr(part, field)) for field in fields)


def _settings(form: TestedForm) -> list[dict[str, str]]:
    """The settings of the form that decide its trades, each in words and with its value."""
    found = [{"text": _setting_words(name), "value": _value(name, value)} for name, value in form.settings.items()]
    if form.brackets:
        found.append({"text": "Stop-loss and target of the configuration", "value": _plain(form.brackets)})
    return found


def _setting_words(name: str) -> str:
    return {
        "risk.entry_collar_pct": "Worst entry price against the last close",
        "risk.entry_stop_limit_pct": "Worst price of an entry that waits for a level, against that level",
        "risk.plain_stop_reserve_pct": "Set aside for a gap if such an entry has no worst price",
        "data.max_daily_move_pct": "Largest daily move of a price before it is not believed",
        "execution.listings": "Listing of the symbols",
        "execution.weekly_rebalance_day": "Day of the weekly decision",
        "execution.min_fresh_data_pct": "Symbols that need a new price before it ranks them",
    }.get(name, name)


_PERCENTAGES = (
    "risk.entry_collar_pct",
    "risk.entry_stop_limit_pct",
    "risk.plain_stop_reserve_pct",
    "execution.min_fresh_data_pct",
)


def _value(name: str, value: object) -> str:
    if name in _PERCENTAGES and value is not None:
        return f"{_plain(value)}%"
    if name == "execution.weekly_rebalance_day" and isinstance(value, int):
        return ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")[value]
    if name == "data.max_daily_move_pct" and isinstance(value, dict):
        return ", ".join(f"{symbol} {_plain(limit)}%" for symbol, limit in value.items())
    return _plain(value)


def _plain(value: object) -> str:
    if value is None:
        return "none"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, dict):
        return ", ".join(f"{key} {_plain(item)}" for key, item in value.items() if item is not None) or "none"
    if isinstance(value, list | tuple):
        return ", ".join(_plain(item) for item in value) or "none"
    return str(value)


# ── What it replaces ─────────────────────────────────────────────────────


def _replaces(config: SystemConfig, name: str, form: TestedForm) -> dict[str, Any] | None:
    store = ReleaseStore(Path(config.storage.strategy_registry_db))
    if name not in store.names():
        return None
    try:
        old = store.get(name)
    except ReleaseError:
        return {
            "release_id": store.get_id(name),
            "since": None,
            "note": None,
            "run_id": None,
            "differences": ["It was changed in the database, so it cannot be compared."],
        }
    return {
        "release_id": old.release_id,
        "since": old.created_at,
        "note": old.note,
        "run_id": old.run_id,
        "differences": _differences(old, form) or [_SAME],
    }


def _differences(old: Release, new: TestedForm) -> list[str]:
    """Every number, symbol, schedule or setting of *new* that differs from the release *old*, in words."""
    before = old.form
    lines: list[str] = []
    if before.strategy != new.strategy:
        lines.append(f"Strategy: {new.strategy}, was {before.strategy}")
    if before.kind != new.kind:
        lines.append(f"Kind: {new.kind}, was {before.kind}")
    fields = _draft_of(before) is not None and _draft_of(new) is not None and before.kind == new.kind
    if fields:
        lines += _rule_changes(before, new)
    else:
        lines += _value_changes("Number", before.parameters, new.parameters)
        if before.schedule != new.schedule:
            lines.append(f"Decides: {new.schedule}, was {before.schedule}")
    for title, one, two in (
        ("Traded symbols", before.symbols, new.symbols),
        ("Other symbols that it reads", before.extra_symbols, new.extra_symbols),
    ):
        if list(one) != list(two) and not (fields and title == "Traded symbols" and new.kind == "single"):
            lines.append(f"{title}: {_plain(list(two))}, was {_plain(list(one))}")
    lines += _value_changes("Setting", before.settings, new.settings)
    if before.brackets != new.brackets:
        lines.append(f"Stop-loss and target: {_plain(new.brackets)}, was {_plain(before.brackets)}")
    if before.source != new.source:
        lines.append("The code of the strategy has changed.")
    if before.code_hash != new.code_hash:
        lines.append("The code of Atlas that decides its trades has changed.")
    return lines


def _rule_changes(before: TestedForm, after: TestedForm) -> list[str]:
    """The changed fields, in the words that the versions of a built strategy use."""
    stored = [
        StoredDefinition(
            name=form.strategy,
            version=0,
            kind=form.kind,
            symbol=form.symbols[0] if form.kind == "single" else "",
            schedule=form.schedule,
            definition=form.parameters,
        )
        for form in (before, after)
    ]
    return [
        f"{change.field}: {change.new}, was {change.old}" if change.old else f"{change.field}: {change.new}"
        for change in changes_between(*stored)
    ]


def _value_changes(word: str, before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    lines = []
    for name in {**before, **after}:
        one, two = before.get(name), after.get(name)
        if one != two:
            title = _setting_words(name) if word == "Setting" else f"{word} {name}"
            lines.append(f"{title}: {_value(name, two)}, was {_value(name, one)}")
    return lines


# ── What the account holds ───────────────────────────────────────────────


def _holds(config: SystemConfig, name: str) -> dict[str, Any] | None:
    """``None`` if the account has never run."""
    state_db = Path(config.storage.live_state_db)
    if not state_db.exists():
        return None
    try:
        positions, orders = what_is_open(name, state_db, Path(config.storage.audit_db))
    except ReleaseError as exc:
        return {"problem": str(exc)}
    return {"positions": positions, "orders": orders}

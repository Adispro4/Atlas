"""What differs between two versions of a built strategy, in words that the form also uses (R59)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import TYPE_CHECKING

from pydantic import BaseModel

from src.strategy.building import check_draft
from src.strategy.components import Component


if TYPE_CHECKING:
    from src.core.definitions import StoredDefinition
    from src.strategy.definition import StrategyDraft


__all__: list[str] = ["Change", "changes_between"]

_LONG_LIST = 10
_NOTHING = "nothing"


@dataclass(frozen=True)
class Change:
    """One field that differs. ``old`` is empty for something that was added."""

    field: str
    old: str
    new: str


def changes_between(before: StoredDefinition, after: StoredDefinition) -> list[Change]:
    """Every field of *after* that differs from *before*, without the name, the note and the creator."""
    changes: list[Change] = []
    old, new = _draft(before), _draft(after)
    if old is None or new is None:
        if json.dumps(before.definition, sort_keys=True) != json.dumps(after.definition, sort_keys=True):
            changes.append(Change("Rules", "", "changed (one of the two can no longer be read field by field)"))
    else:
        _compare(old.definition, new.definition, (), changes)
    for title, one, other in (
        ("Symbol", before.symbol, after.symbol),
        ("Decides", before.schedule, after.schedule),
        ("Idea", before.idea, after.idea),
        ("Batch of ideas", before.batch, after.batch),
    ):
        if one != other:
            changes.append(Change(title, _words(one), _words(other)))
    return changes


def _draft(item: StoredDefinition) -> StrategyDraft | None:
    """The stored version as the classes read it, or ``None`` if they no longer accept it."""
    draft, _problems = check_draft(
        {"definition": dict(item.definition), "symbol": item.symbol, "schedule": item.schedule}
    )
    return draft


def _compare(old: object, new: object, path: tuple[str, ...], changes: list[Change]) -> None:
    if old == new:
        return
    if isinstance(old, BaseModel) and isinstance(new, BaseModel) and type(old) is type(new):
        for name, info in type(old).model_fields.items():
            if name not in {"type", "kind", "name"}:
                _compare(getattr(old, name), getattr(new, name), (*path, info.title or name), changes)
    elif _is_list_of_components(old) and _is_list_of_components(new):
        _compare_lists(old, new, path, changes)  # type: ignore[arg-type]
    elif isinstance(old, tuple) and isinstance(new, tuple) and max(len(old), len(new)) > _LONG_LIST:
        for title, items in (
            ("added", [item for item in new if item not in old]),
            ("removed", [item for item in old if item not in new]),
        ):
            if items:
                changes.append(Change(f"{_field(path)}, {title}", "", _words(tuple(items))))
    else:
        changes.append(Change(_field(path), _words(old), _words(new)))


def _is_list_of_components(value: object) -> bool:
    return isinstance(value, tuple) and all(isinstance(item, Component) for item in value)


def _compare_lists(
    old: tuple[Component, ...], new: tuple[Component, ...], path: tuple[str, ...], changes: list[Change]
) -> None:
    """Entries that are the same are passed over, so that one removed entry does not change all that follow."""
    for tag, start, end, new_start, new_end in SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        pairs = min(end - start, new_end - new_start)
        for offset in range(pairs):
            _compare(old[start + offset], new[new_start + offset], (*path, str(new_start + offset + 1)), changes)
        changes.extend(Change(f"{_field(path)}, removed", "", _words(item)) for item in old[start + pairs : end])
        changes.extend(Change(f"{_field(path)}, added", "", _words(item)) for item in new[new_start + pairs : new_end])


def _field(path: tuple[str, ...]) -> str:
    return " \u203a ".join(path) if path else "Rules"


def _words(value: object) -> str:
    if value is None or value == "":
        return _NOTHING
    if isinstance(value, Component):
        return value.text()
    if isinstance(value, BaseModel):
        return "rules" if "when" in type(value).model_fields else "other rules"
    if isinstance(value, tuple):
        return ", ".join(_words(item) for item in value)
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)

"""Checking and saving a strategy that was built from components, for the commands and the pages alike (R104)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from src.core.definitions import DefinitionStore, StoredDefinition
from src.strategy.definition import StrategyDraft, problems_of, read_draft


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = ["check_draft", "save_draft"]


def check_draft(values: Any) -> tuple[StrategyDraft | None, list[dict[str, str]]]:
    """The strategy in *values*, or what is wrong with which field."""
    if not isinstance(values, dict):
        return None, [{"field": "", "text": "it must be a JSON object"}]
    try:
        return read_draft(values), []
    except ValidationError as exc:
        return None, problems_of(exc)
    except RecursionError:
        return None, [{"field": "definition", "text": "its parts are nested too deeply"}]


def save_draft(
    draft: StrategyDraft, store: DefinitionStore, *, implementations: Path, copied_from: str | None = None
) -> StoredDefinition:
    """Save *draft* as a version. Raises ``ValueError`` for a name that cannot be used, and ``sqlite3.Error``."""
    name = draft.definition.name
    if (implementations / f"{name}.py").exists():
        msg = f"there is already a strategy {name}, written as code. Choose another name"
        raise ValueError(msg)
    source = None
    if copied_from is not None:
        origin = store.get(copied_from)
        if origin is None:
            msg = f"there is no strategy {copied_from} to copy from"
            raise ValueError(msg)
        source = f"{origin.name} {origin.version}"
    elif (newest := store.get(name)) is not None:
        source = newest.copied_from
    return store.save(
        StoredDefinition(
            name=name,
            version=0,
            kind=draft.definition.kind,
            symbol=draft.symbol,
            schedule=draft.schedule,
            definition=draft.definition.model_dump(mode="json"),
            idea=draft.idea,
            note=draft.note,
            created_by=draft.created_by,
            batch=draft.batch,
            copied_from=source,
        )
    )

"""Versions of built strategies in the research database."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from src.core.definitions import DefinitionStore, StoredDefinition


if TYPE_CHECKING:
    from pathlib import Path

NEW = StoredDefinition("dip", 0, "single", "KO", "daily", {"name": "dip", "days": 2}, idea="Buy after a fall")


@pytest.fixture
def store(tmp_path: Path) -> DefinitionStore:
    return DefinitionStore(tmp_path / "research" / "registry.sqlite")


def test_reading_creates_nothing(store: DefinitionStore, tmp_path: Path) -> None:
    assert (store.get("dip"), store.versions("dip"), store.newest()) == (None, [], [])
    assert store.delete("dip") is False
    assert not (tmp_path / "research").exists()


def test_a_database_without_the_table_holds_none(store: DefinitionStore, tmp_path: Path) -> None:
    (tmp_path / "research").mkdir()
    sqlite3.connect(tmp_path / "research" / "registry.sqlite").close()

    assert store.newest() == []


def test_each_save_adds_a_version_and_keeps_the_old_ones(store: DefinitionStore) -> None:
    first = store.save(replace(NEW, note="first", created_by="agent", batch="ideas 1"))
    second = store.save(replace(NEW, definition={"name": "dip", "days": 3}))

    assert (first.version, second.version) == (1, 2)
    assert store.get("dip") == second
    assert store.get("dip", 1) == first
    assert store.versions("dip") == [second, first]
    assert store.newest() == [second]
    assert (first.created_by, first.batch, first.note) == ("agent", "ideas 1", "first")
    assert (first.file, first.created_at[-6:]) == ("built_single", "+00:00")


def test_saving_without_a_change_adds_no_version(store: DefinitionStore) -> None:
    saved = store.save(NEW)

    assert store.save(replace(NEW, definition={"days": 2, "name": "dip"}, note="again")) == saved


@pytest.mark.parametrize("change", [{"symbol": "PEP"}, {"schedule": "weekly"}, {"idea": "another"}])
def test_the_symbol_the_schedule_and_the_idea_belong_to_a_version(
    store: DefinitionStore, change: dict[str, str]
) -> None:
    store.save(NEW)

    assert store.save(replace(NEW, **change)).version == 2  # type: ignore[arg-type]


def test_a_deleted_strategy_keeps_its_versions_and_numbers(store: DefinitionStore) -> None:
    store.save(NEW)
    store.save(replace(NEW, name="other"))

    assert store.delete("dip") is True
    assert store.delete("dip") is False
    assert store.get("dip") is None
    assert [item.name for item in store.newest()] == ["other"]
    old = store.get("dip", 1)
    assert old is not None
    assert old.deleted_at is not None

    assert store.save(NEW).version == 2
    assert [item.name for item in store.newest()] == ["dip", "other"]


def test_two_savers_never_get_the_same_number(store: DefinitionStore) -> None:
    store.save(NEW)

    def save(number: int) -> int:
        return store.save(replace(NEW, definition={"days": number})).version

    with ThreadPoolExecutor(8) as pool:
        assert sorted(pool.map(save, range(10, 40))) == list(range(2, 32))

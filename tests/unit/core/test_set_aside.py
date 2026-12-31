"""Versions of strategies that are set aside, and taken back."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.core import set_aside
from src.core.set_aside import MAX_REASON, SetAsideStore


if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def store(tmp_path: Path) -> SetAsideStore:
    return SetAsideStore(tmp_path / "research" / "registry.sqlite")


@pytest.fixture(autouse=True)
def releases(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the releases in use of every strategy."""
    names: list[str] = []
    monkeypatch.setattr(set_aside, "_releases_of", lambda _store, _strategy: names)
    return names


def _database(store: SetAsideStore) -> None:
    store._database.parent.mkdir()


def test_reading_creates_nothing(store: SetAsideStore, tmp_path: Path) -> None:
    assert store.get("dip", 1) is None
    assert not (tmp_path / "research").exists()


def test_a_decision_holds_for_one_version_until_it_is_taken_back(store: SetAsideStore) -> None:
    _database(store)
    store.add("dip", 2, "  too few trades ", created_by="agent")

    found = store.get("dip", 2)
    assert found is not None
    assert (found.strategy, found.version, found.reason, found.created_by) == ("dip", 2, "too few trades", "agent")
    assert (store.get("dip", 1), store.get("dip", 3), store.get("trend", 2)) == (None, None, None)

    store.take_back("dip", 2)
    assert store.get("dip", 2) is None
    store.add("dip", 2, "now for good")
    again = store.get("dip", 2)
    assert again is not None
    assert again.reason == "now for good"


def test_what_makes_no_sense_is_refused(store: SetAsideStore, releases: list[str]) -> None:
    _database(store)
    for reason in ("  ", "x" * (MAX_REASON + 1)):
        with pytest.raises(ValueError, match="say why, in at most 500 characters"):
            store.add("dip", 1, reason)
    with pytest.raises(ValueError, match="version 1 of dip is not set aside"):
        store.take_back("dip", 1)
    releases.append("dip_ko")
    with pytest.raises(ValueError, match="dip is released for trading as dip_ko. Retire it first"):
        store.add("dip", 1, "no edge")
    releases.clear()
    store.add("dip", 1, "no edge")
    with pytest.raises(ValueError, match="set aside already"):
        store.add("dip", 1, "no edge")

"""Releases: what is stored, what they depend on, and when they may not open positions."""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from src.core import releases
from src.core.config import SystemConfig
from src.core.drift import Expected
from src.core.releases import (
    Release,
    ReleaseError,
    ReleaseStore,
    TestedForm,
    settings_today,
    shared_code_hash,
    trade_settings,
    what_is_open,
    why_no_entries,
)


if TYPE_CHECKING:
    from pathlib import Path


SOURCE = "from src.strategy.base import BaseStrategy\n"


def form(**values: Any) -> TestedForm:
    config = values.pop("config", SystemConfig())
    base = TestedForm(
        strategy="trend",
        kind="single",
        source=SOURCE,
        parameters={"length": 20, "rules": [{"limit": 30.0}]},
        symbols=["KO"],
        extra_symbols=[],
        schedule="daily",
        settings=trade_settings(config, kind="single", schedule="daily", symbols=["KO"]),
        brackets=None,
        code_hash=shared_code_hash(SOURCE),
    )
    return replace(base, **values)


def release(release_id: str = "r1", name: str = "trend", **values: Any) -> Release:
    return Release(release_id=release_id, name=name, form=form(**values), run_id="run", created_at="2026-12-30")


@pytest.fixture
def store(tmp_path: Path) -> ReleaseStore:
    return ReleaseStore(tmp_path / "registry.sqlite")


@pytest.fixture
def atlas_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of the code that releases depend on, which a test can change."""
    root = tmp_path / "atlas"
    ignore = shutil.ignore_patterns("__pycache__")
    for package in ("core", "strategy", "indicators"):
        shutil.copytree(releases._ROOT / "src" / package, root / "src" / package, ignore=ignore)
    monkeypatch.setattr(releases, "_ROOT", root)
    return root


def config(**sections: dict[str, Any]) -> SystemConfig:
    return SystemConfig.model_validate(sections)


# ── The store ────────────────────────────────────────────────────────────────


def test_a_release_comes_back_as_it_was_saved(store: ReleaseStore) -> None:
    saved = replace(
        release(), stages=[{"name": "trades", "value": 3}], combinations_tried=4, unseen_from="2025-01-01", note="n"
    )
    store.add(saved)
    assert store.get("trend") == saved
    assert store.names() == ["trend"]


def test_a_new_release_replaces_the_old_one_and_both_are_kept(store: ReleaseStore, tmp_path: Path) -> None:
    store.add(release("r1"))
    store.add(release("r2", parameters={"length": 50}))
    store.add(release("r3", name="other"))
    assert store.get("trend").release_id == "r2"
    connection = sqlite3.connect(tmp_path / "registry.sqlite")
    rows = connection.execute("SELECT release_id, retired_reason FROM strategy_releases ORDER BY release_id")
    assert rows.fetchall() == [("r1", "replaced by r2"), ("r2", None), ("r3", None)]
    connection.close()


def test_a_retired_release_is_no_longer_found(store: ReleaseStore) -> None:
    store.add(release())
    store.retire("trend", "no longer wanted")
    assert store.names() == []
    with pytest.raises(ReleaseError, match="there is no release trend"):
        store.get("trend")
    with pytest.raises(ReleaseError, match="there is no release trend"):
        store.retire("trend", "again")


def test_reading_creates_no_database(store: ReleaseStore, tmp_path: Path) -> None:
    assert store.names() == []
    with pytest.raises(ReleaseError, match="promote"):
        store.get("trend")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE strategy_releases SET form = replace(form, '20', '21')",
        "UPDATE strategy_releases SET form = replace(form, 'import', 'import  ')",
        "UPDATE strategy_releases SET form = 'broken'",
        "UPDATE strategy_releases SET form = '{}'",
        "UPDATE strategy_releases SET fingerprint = 'x'",
    ],
)
def test_a_release_changed_in_the_database_is_refused(store: ReleaseStore, tmp_path: Path, change: str) -> None:
    store.add(release())
    connection = sqlite3.connect(tmp_path / "registry.sqlite")
    connection.execute(change)
    connection.commit()
    connection.close()
    with pytest.raises(ReleaseError, match="was changed after its promotion"):
        store.get("trend")
    store.retire("trend", "damaged")  # and it can still be taken out of use


def test_a_file_that_is_no_database_is_an_error_and_not_an_empty_list(store: ReleaseStore, tmp_path: Path) -> None:
    (tmp_path / "registry.sqlite").write_text("not a database, and long enough to have a header" * 10)
    with pytest.raises(ReleaseError, match="cannot be read"):
        store.names()


def test_the_fingerprint_covers_every_part_of_the_form() -> None:
    changed = {
        "strategy": "x",
        "kind": "universe",
        "source": "x",
        "parameters": {},
        "symbols": ["PEP"],
        "extra_symbols": ["SPY"],
        "schedule": "weekly",
        "settings": {},
        "brackets": {},
        "code_hash": "x",
    }
    assert set(changed) == {item.name for item in releases.fields(TestedForm)}
    prints = {form(**{name: value}).fingerprint for name, value in changed.items()} | {form().fingerprint}
    assert len(prints) == len(changed) + 1
    assert TestedForm.from_json(form().to_json()).fingerprint == form().fingerprint


# ── Code and settings ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("file", "counts"),
    [
        ("core/order_rules.py", True),
        ("core/precision.py", True),  # imported by a module that counts
        ("strategy/decision.py", True),
        ("indicators/core.py", True),
        ("core/logging.py", False),
        ("core/config.py", False),
        ("strategy/implementations/sma_crossover.py", False),
    ],
)
def test_the_code_hash_covers_what_decides_trades(atlas_copy: Path, file: str, counts: bool) -> None:
    before = shared_code_hash(SOURCE)
    path = atlas_copy / "src" / file
    path.write_text(path.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    assert (shared_code_hash(SOURCE) != before) == counts


def test_the_code_hash_follows_the_imports_of_the_strategy(atlas_copy: Path) -> None:
    custom = atlas_copy / "src/indicators/custom.py"
    uses_it = SOURCE + "def f():\n    from src.indicators.custom import anything\n"
    plain, special = shared_code_hash(SOURCE), shared_code_hash(uses_it)
    custom.write_text(custom.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    assert shared_code_hash(SOURCE) == plain
    assert shared_code_hash(uses_it) != special


def test_line_endings_do_not_count(atlas_copy: Path) -> None:
    path = atlas_copy / "src/core/order_rules.py"
    text = path.read_bytes().replace(b"\r\n", b"\n")  # git may have written it with either
    path.write_bytes(text)
    before = shared_code_hash(SOURCE)
    path.write_bytes(text.replace(b"\n", b"\r\n"))
    assert shared_code_hash(SOURCE) == before


def test_new_library_versions_count(monkeypatch: pytest.MonkeyPatch) -> None:
    before = shared_code_hash(SOURCE)
    monkeypatch.setattr(releases, "version", lambda _name: "99.0")
    assert shared_code_hash(SOURCE) != before


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("from src.strategy.implementations.sma_crossover import X", "file of another strategy"),
        ("import src.strategy.implementations.sma_crossover", "file of another strategy"),
        ("from .sma_crossover import X", "relative import"),
    ],
)
def test_a_strategy_that_uses_another_ones_file_is_refused(source: str, message: str) -> None:
    with pytest.raises(ReleaseError, match=message):
        shared_code_hash(source)


def test_the_settings_are_those_that_apply_to_the_strategy() -> None:
    today = config(data={"max_daily_move_pct": 20, "max_daily_move_pct_by_symbol": {"KO": 40, "PEP": 50}})
    assert trade_settings(today, kind="single", schedule="daily", symbols=["KO", "CSCO"]) == {
        "risk.entry_collar_pct": 2.0,
        "risk.entry_stop_limit_pct": 2.0,
        "risk.plain_stop_reserve_pct": 5.0,
        "data.max_daily_move_pct": {"CSCO": 20.0, "KO": 40.0},
    }
    weekly = trade_settings(today, kind="universe", schedule="weekly", symbols=[])
    assert {"execution.weekly_rebalance_day", "execution.min_fresh_data_pct"} < set(weekly)


def test_another_listing_of_a_symbol_is_a_changed_setting(store: ReleaseStore) -> None:
    """In both directions: a listing that was added, and one that was removed."""
    listed = config(execution={"listings": {"KO": {"primary_exchange": "NYSE"}, "PEP": {}}})
    mine = release()
    store.add(mine)
    assert "execution.listings" in str(why_no_entries(store, mine, listed))
    with_listing = replace(mine, form=replace(mine.form, settings=settings_today(mine.form, listed)))
    assert set(with_listing.form.settings["execution.listings"]) == {"KO"}
    assert why_no_entries(store, with_listing, listed) is None
    assert "execution.listings is null and was" in str(why_no_entries(store, with_listing, config()))


def test_a_changed_setting_blocks_entries_until_the_test_was_repeated(store: ReleaseStore) -> None:
    mine = release()
    store.add(mine)
    assert why_no_entries(store, mine, config()) is None
    assert why_no_entries(store, mine, config(capital={"strategy_weights": {"trend": 0.3}})) is None

    changed = config(risk={"entry_collar_pct": 3})
    reason = why_no_entries(store, mine, changed)
    assert reason is not None
    assert "risk.entry_collar_pct is 3.0 and was 2.0" in reason
    assert "research.py recheck trend" in reason

    store.record_check(mine, mine.form.code_hash, settings_today(mine.form, changed), None)
    assert why_no_entries(store, mine, changed) is None
    assert why_no_entries(store, mine, config(risk={"entry_collar_pct": 4})) is not None


def test_a_different_result_goes_on_blocking_and_the_newest_check_counts(
    store: ReleaseStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = release()
    store.add(mine)
    monkeypatch.setattr(releases, "version", lambda _name: "99.0")
    code, settings = shared_code_hash(SOURCE), settings_today(mine.form, config())
    assert "the code of Atlas" in str(why_no_entries(store, mine, config()))
    store.record_check(mine, code, settings, None)
    assert why_no_entries(store, mine, config()) is None
    store.record_check(mine, code, settings, "one trade less")
    assert "one trade less" in str(why_no_entries(store, mine, config()))


# ── What an account holds ────────────────────────────────────────────────────


def _account(folder: Path) -> tuple[Path, Path]:
    state, audit = folder / "state.sqlite", folder / "audit.sqlite"
    connection = sqlite3.connect(state)
    connection.execute("CREATE TABLE strategy_positions (strategy_name TEXT, symbol TEXT, quantity REAL)")
    connection.executemany(
        "INSERT INTO strategy_positions VALUES (?, ?, ?)", [("trend", "KO", -5), ("trend", "PEP", 0), ("x", "KO", 9)]
    )
    connection.commit()
    connection.close()
    connection = sqlite3.connect(audit)
    connection.execute("CREATE TABLE order_audit (strategy_name TEXT, status TEXT)")
    connection.executemany(
        "INSERT INTO order_audit VALUES (?, ?)",
        [("trend", "SUBMITTED"), ("trend", "PENDING_CANCEL"), ("trend", "FILLED"), ("x", "SUBMITTED")],
    )
    connection.commit()
    connection.close()
    return state, audit


def test_positions_and_working_orders_of_a_name(tmp_path: Path) -> None:
    assert what_is_open("trend", *_account(tmp_path)) == ({"KO": -5.0}, 2)


def test_a_name_that_never_traded_has_nothing_open(tmp_path: Path) -> None:
    assert what_is_open("nobody", *_account(tmp_path)) == ({}, 0)


def test_an_account_that_cannot_be_read_is_an_error(tmp_path: Path) -> None:
    state, audit = _account(tmp_path)
    with pytest.raises(ReleaseError, match="cannot be read"):
        what_is_open("trend", state, tmp_path / "missing.sqlite")
    assert not (tmp_path / "missing.sqlite").exists()
    audit.write_text("no database" * 100)
    with pytest.raises(ReleaseError, match="cannot be read"):
        what_is_open("trend", state, audit)


# ── What the drift check compares with (R73) ─────────────────────────────


EXPECTED = Expected(returns=[0.01, -0.01], closings=(1, 4), slippage_bps=5.0)


def _sql(database: Path, statement: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(database)
    with connection:
        rows = connection.execute(statement).fetchall()
    connection.close()
    return rows


@pytest.mark.parametrize("expected", [EXPECTED, None], ids=["measured", "not measured"])
def test_what_is_expected_is_stored_with_the_release(store: ReleaseStore, expected: Expected | None) -> None:
    store.add(replace(release(), expected=expected))
    assert store.get("trend").expected == expected


def test_a_database_without_the_column_is_read_and_gets_it_with_the_next_release(
    store: ReleaseStore, tmp_path: Path
) -> None:
    database = tmp_path / "registry.sqlite"
    store.add(release("r1"))
    _sql(database, "ALTER TABLE strategy_releases DROP COLUMN expected")

    assert store.get("trend").expected is None
    assert "expected" not in [row[1] for row in _sql(database, "PRAGMA table_info(strategy_releases)")], "only read"

    store.add(replace(release("r2"), expected=EXPECTED))
    assert store.get("trend").expected == EXPECTED
    assert store.get_id("trend") is not None


@pytest.mark.parametrize("text", ["not json", "[]", "{}", '{"returns": "x", "closings": null, "slippage_bps": 1}'])
def test_a_release_with_damaged_expectations_is_refused(store: ReleaseStore, tmp_path: Path, text: str) -> None:
    store.add(release())
    _sql(tmp_path / "registry.sqlite", f"UPDATE strategy_releases SET expected = '{text}'")  # noqa: S608
    with pytest.raises(ReleaseError, match="Promote the strategy again"):
        store.get("trend")

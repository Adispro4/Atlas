"""``research.py replay --only-newest`` deletes only earlier replays of the same release."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

from src.backtest.strategy_runs import RunStore


if TYPE_CHECKING:
    from pathlib import Path


def add(database: Path, run_id: str, release_id: str | None, created: str, status: str = "finished") -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO backtest_runs (run_id, release_id, created_at, status, request, settings) "
            "VALUES (?, ?, ?, ?, '{}', '{}')",
            (run_id, release_id, created, status),
        )
        connection.execute("INSERT INTO backtest_signals (run_id, number) VALUES (?, 1)", (run_id,))


def ids(database: Path, table: str = "backtest_runs") -> set[str]:
    with closing(sqlite3.connect(database)) as connection:
        return {row[0] for row in connection.execute(f"SELECT run_id FROM {table}")}  # noqa: S608


def test_only_earlier_ended_replays_of_the_release_go(tmp_path: Path) -> None:
    database = tmp_path / "registry.sqlite"
    store = RunStore(database)
    for status in ("finished", "failed", "stopped", "running"):
        add(database, f"old-{status}", "r1", "2026-01-01", status)
    add(database, "other-release", "r2", "2026-01-01")
    add(database, "no-replay", None, "2026-01-01")
    add(database, "behind-release", "r1", "2026-01-01")
    add(database, "reference", "r1", "2026-01-01")
    add(database, "new", "r1", "2026-01-02")
    add(database, "later", "r1", "2026-01-03")
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE strategy_releases (run_id TEXT)")
        connection.execute("INSERT INTO strategy_releases VALUES ('behind-release')")
        connection.execute("CREATE TABLE backtest_references (run_id TEXT)")
        connection.execute("INSERT INTO backtest_references VALUES ('reference')")

    assert store.delete_earlier_replays("new") == 3

    kept = {"old-running", "other-release", "no-replay", "behind-release", "reference", "new", "later"}
    assert ids(database) == kept
    assert ids(database, "backtest_signals") == kept


def test_a_run_that_is_no_finished_replay_deletes_nothing(tmp_path: Path) -> None:
    database = tmp_path / "registry.sqlite"
    store = RunStore(database)
    add(database, "old", "r1", "2026-01-01")
    add(database, "failed", "r1", "2026-01-02", "failed")
    add(database, "no-replay", None, "2026-01-02")

    for run_id in ("failed", "no-replay", "unknown"):
        assert store.delete_earlier_replays(run_id) == 0
    assert ids(database) == {"old", "failed", "no-replay"}

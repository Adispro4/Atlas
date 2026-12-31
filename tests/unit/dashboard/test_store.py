"""Reading the trading databases, and the state of an account."""

from __future__ import annotations

import hashlib
import sqlite3
import sys
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from src.core.run_window import trading_lock
from src.dashboard import store
from src.dashboard.store import RunState, account_state, file_facts, read_account
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.settings import Account, Settings


@pytest.fixture
def account(settings: Settings) -> Account:
    return settings.accounts[0]


def _hashes(account: Account) -> list[str]:
    return [hashlib.sha256(path.read_bytes()).hexdigest() for path in (account.state_db, account.audit_db)]


def test_no_files_yet(account: Account) -> None:
    snapshot = read_account(account, "GBP")

    assert (snapshot.equity, snapshot.open_positions, snapshot.last_heartbeat, snapshot.problems) == (
        None,
        None,
        None,
        (),
    )
    assert not account.state_db.exists()
    assert not account.audit_db.exists()


def test_empty_databases_have_nothing_yet(account: Account) -> None:
    account.state_db.write_bytes(b"")
    with sqlite3.connect(account.audit_db) as connection:
        connection.execute("CREATE TABLE other (x)")
    connection.close()

    snapshot = read_account(account, "GBP")

    assert (snapshot.equity, snapshot.open_positions, snapshot.problems) == (None, None, ())


def test_databases_of_the_real_code_are_read_and_left_alone(account: Account) -> None:
    make_databases(account.state_db, account.audit_db, equity="101234.56", positions=2)
    before = _hashes(account)

    snapshot = read_account(account, "GBP")

    assert snapshot.problems == ()
    assert snapshot.equity is not None
    assert snapshot.equity.session_date == date(2026, 3, 20)
    assert snapshot.equity.equity == Decimal("101234.56")
    assert snapshot.equity.as_of.tzinfo is not None
    assert snapshot.open_positions == 2
    assert snapshot.last_heartbeat is not None
    assert _hashes(account) == before


def test_a_path_with_special_characters(tmp_path: Path, account: Account) -> None:
    folder = tmp_path / ("a b# % c" if sys.platform == "win32" else "a b#?% c")
    folder.mkdir()
    moved = replace(account, state_db=folder / "s.sqlite", audit_db=folder / "a.sqlite")
    make_databases(moved.state_db, moved.audit_db, positions=1)

    assert read_account(moved, "GBP").open_positions == 1


def test_damaged_file_is_a_problem_in_words(account: Account) -> None:
    make_databases(account.state_db, account.audit_db)
    account.audit_db.write_bytes(b"this is not a database, " * 200)

    snapshot = read_account(account, "GBP")

    assert snapshot.equity is None
    assert snapshot.open_positions == 2
    assert snapshot.problems == ("audit.sqlite cannot be read: file is not a database",)


def test_locked_database_is_a_problem_in_words(account: Account, monkeypatch: pytest.MonkeyPatch) -> None:
    make_databases(account.state_db, account.audit_db)
    monkeypatch.setattr(store, "_TIMEOUT_SECONDS", 0.05)
    writer = sqlite3.connect(account.audit_db, isolation_level=None)
    try:
        # With a write-ahead log a writer does not stop readers. Without one it does.
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")

        snapshot = read_account(account, "GBP")
    finally:
        writer.close()

    assert snapshot.equity is None
    assert snapshot.problems == ("audit.sqlite cannot be read: database is locked",)
    assert snapshot.open_positions == 2


def test_writer_in_the_middle_of_a_write_does_not_stop_reading(account: Account) -> None:
    make_databases(account.state_db, account.audit_db)
    writer = sqlite3.connect(account.audit_db, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("UPDATE portfolio_equity SET equity = 1")

        snapshot = read_account(account, "GBP")
    finally:
        writer.close()

    assert snapshot.problems == ()
    assert snapshot.equity is not None
    assert snapshot.equity.equity == Decimal("101234.56")


@pytest.mark.parametrize(
    ("column", "value"),
    [("equity", "many"), ("equity", float("inf")), ("as_of", "2026-03-20T10:00:00"), ("session_date", "soon")],
)
def test_wrong_values_are_a_problem(account: Account, column: str, value: object) -> None:
    make_databases(account.state_db, account.audit_db)
    with sqlite3.connect(account.audit_db) as connection:
        connection.execute(f"UPDATE portfolio_equity SET {column} = ?", (value,))  # noqa: S608
    connection.close()

    snapshot = read_account(account, "GBP")

    assert snapshot.equity is None
    assert len(snapshot.problems) == 1
    assert "audit.sqlite" in snapshot.problems[0]


def test_missing_column_is_a_problem(account: Account) -> None:
    with sqlite3.connect(account.audit_db) as connection:
        connection.execute("CREATE TABLE portfolio_equity (session_date TEXT)")
    connection.close()

    assert "no such column" in read_account(account, "GBP").problems[0]


def test_stopped_then_running(account: Account) -> None:
    assert account_state(account).state is RunState.STOPPED

    with trading_lock("paper"):
        running = account_state(account)

    assert (running.state, running.process_running) == (RunState.RUNNING, True)
    # The lock file stays behind, and does not count.
    assert account_state(account).state is RunState.STOPPED


def test_halted_says_whether_the_process_runs(account: Account) -> None:
    account.kill_switch_file.write_text("", encoding="utf-8")

    stopped = account_state(account)
    with trading_lock("paper"):
        running = account_state(account)

    assert (stopped.state, stopped.process_running) == (RunState.HALTED, False)
    assert (running.state, running.process_running) == (RunState.HALTED, True)


def test_kill_switch_of_one_account_does_not_halt_another(settings: Settings) -> None:
    paper, live = settings.accounts
    live.kill_switch_file.write_text("", encoding="utf-8")

    assert account_state(paper).state is RunState.STOPPED
    assert account_state(live).state is RunState.HALTED


def test_state_that_cannot_be_read_is_unknown(account: Account, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(path: Path) -> bool:
        raise PermissionError(path)

    monkeypatch.setattr(store, "is_locked", fail)

    assert account_state(account).state is RunState.UNKNOWN


def test_file_facts_count_the_write_ahead_file(tmp_path: Path) -> None:
    database = tmp_path / "x.sqlite"
    assert (file_facts(database).size, file_facts(database).modified) == (None, None)

    database.write_bytes(b"1234")
    database.with_name("x.sqlite-wal").write_bytes(b"12")

    facts = file_facts(database)
    assert facts.size == 6
    assert facts.modified is not None

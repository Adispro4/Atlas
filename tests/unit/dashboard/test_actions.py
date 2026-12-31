"""The one door for changes, and the database that records them."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import TYPE_CHECKING

import pytest

from src.core.errors import ConfigurationError
from src.dashboard import own_db
from src.dashboard.actions import ACTIONS, Action, ActionRefused, ActionRunner, RequestInfo, set_currency, set_theme
from src.dashboard.own_db import OwnDatabase


if TYPE_CHECKING:
    from pathlib import Path


_WHO = RequestInfo(who="operator", from_address="127.0.0.1")


@pytest.fixture
def database(tmp_path: Path) -> OwnDatabase:
    return OwnDatabase(tmp_path / "data" / "dashboard.sqlite")


def test_done_action_is_recorded_from_start_to_end(database: OwnDatabase) -> None:
    def function() -> str:
        assert database.recent_actions()[0].status == "started"
        return set_currency(database, "USD")

    outcome = ActionRunner(database).run(_WHO, "display.currency", "dashboard", {"value": "USD"}, function)

    record = database.recent_actions()[0]
    assert (outcome.status, outcome.result) == ("done", "Money is shown in USD.")
    assert (record.id, record.who, record.from_address) == (outcome.action_id, "operator", "127.0.0.1")
    assert (record.action, record.target, record.status) == ("display.currency", "dashboard", "done")
    assert json.loads(record.details) == {"value": "USD"}
    assert record.at.endswith("+00:00")
    assert record.finished_at is not None


def test_failed_action_is_recorded_without_the_trace(database: OwnDatabase, caplog: pytest.LogCaptureFixture) -> None:
    def function() -> str:
        msg = "secret detail"
        raise OSError(msg)

    with caplog.at_level(logging.ERROR):
        outcome = ActionRunner(database).run(_WHO, "display.theme", "dashboard", {}, function)

    assert outcome.status == "failed"
    assert "secret detail" not in outcome.result
    reference = outcome.result.split("reference ")[1].split(")")[0]
    assert reference in caplog.text
    assert database.recent_actions()[0].result == outcome.result


@pytest.mark.parametrize("function", [set_currency, set_theme])
def test_value_that_is_not_offered_is_refused(database: OwnDatabase, function: object) -> None:
    with pytest.raises(ActionRefused):
        function(database, "purple")  # type: ignore[operator]


def test_unknown_action_is_not_run(database: OwnDatabase) -> None:
    ran: list[bool] = []

    outcome = ActionRunner(database).run(_WHO, "account.delete", "x", {}, lambda: ran.append(True) or "")

    assert outcome.status == "refused"
    assert not ran
    assert database.recent_actions()[0].status == "refused"


def test_action_that_needs_confirmation(database: OwnDatabase) -> None:
    runner = ActionRunner(database, {"test.stop": Action("test.stop", "Stop.", needs_confirmation=True)})

    refused = runner.run(_WHO, "test.stop", "x", {}, lambda: "Stopped.")
    done = runner.run(_WHO, "test.stop", "x", {}, lambda: "Stopped.", confirmed=True)

    assert (refused.status, done.status) == ("refused", "done")


def test_action_that_cannot_be_recorded_is_not_run(database: OwnDatabase) -> None:
    database.path.write_bytes(b"not a database " * 500)
    ran: list[bool] = []

    with pytest.raises(sqlite3.DatabaseError):
        ActionRunner(database).run(_WHO, "display.theme", "x", {}, lambda: ran.append(True) or "")

    assert not ran


def test_every_action_says_what_it_does() -> None:
    assert all(name == action.name and action.description.endswith(".") for name, action in ACTIONS.items())


def test_database_keeps_its_content_and_newest_actions_come_first(database: OwnDatabase) -> None:
    database.set_setting("theme", "dark")
    database.set_setting("theme", "light")
    for number in range(55):
        database.start_action(who="w", from_address="a", action=str(number), target="t", details={})

    again = OwnDatabase(database.path)

    assert again.get_setting("theme") == "light"
    assert again.get_setting("currency") is None
    assert [a.action for a in again.recent_actions()][:2] == ["54", "53"]
    assert len(again.recent_actions()) == 50
    with sqlite3.connect(database.path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("SELECT version FROM schema_version").fetchall() == [(2,)]
    connection.close()


def test_database_of_a_newer_atlas_is_refused(database: OwnDatabase) -> None:
    with sqlite3.connect(database.path) as connection:
        connection.execute("UPDATE schema_version SET version = 3")
    connection.close()

    with pytest.raises(ConfigurationError, match="schema version 3"):
        OwnDatabase(database.path)


def test_damaged_database_is_refused_by_name(tmp_path: Path) -> None:
    path = tmp_path / "dashboard.sqlite"
    path.write_bytes(b"not a database " * 500)

    with pytest.raises(ConfigurationError, match="dashboard.sqlite"):
        OwnDatabase(path)


def test_a_database_of_version_1_keeps_its_content_and_gets_the_new_table(database: OwnDatabase) -> None:
    database.set_setting("theme", "dark")
    database.add_wish("a wish", "trend")
    database.start_action(who="w", from_address="a", action="x", target="t", details={})
    with sqlite3.connect(database.path) as connection:
        connection.execute("DROP TABLE config_changes")
        connection.execute("UPDATE schema_version SET version = 1")
    connection.close()

    upgraded = OwnDatabase(database.path)

    assert upgraded.get_setting("theme") == "dark"
    assert [wish.text for wish in upgraded.wishes()] == ["a wish"]
    assert [action.action for action in upgraded.recent_actions()] == ["x"]
    assert upgraded.config_changes(database.path) == []
    with sqlite3.connect(database.path) as connection:
        assert connection.execute("SELECT version FROM schema_version").fetchall() == [(2,)]
    connection.close()


_STOP = {"test.stop": Action("test.stop", "Stop.", needs_confirmation=True)}


@pytest.mark.parametrize("broken", ["locked", "missing", "damaged"])
def test_run_first_acts_although_the_database_cannot_record(
    database: OwnDatabase, broken: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ran: list[bool] = []
    other = sqlite3.connect(database.path)
    if broken == "locked":
        monkeypatch.setattr(own_db, "_SHORT_TIMEOUT_SECONDS", 0.0)
        other.execute("BEGIN EXCLUSIVE")
        other.execute("INSERT INTO settings (key, value) VALUES ('a', 'b')")
    else:
        other.close()
        database.path.unlink()
        if broken == "damaged":
            database.path.write_bytes(b"not a database " * 500)

    with caplog.at_level(logging.ERROR):
        outcome = ActionRunner(database, _STOP).run_first(
            _WHO, "test.stop", "x", {}, lambda: ran.append(True) or "Stopped.", confirmed=True
        )
    other.close()

    assert (ran, outcome.status, outcome.result, outcome.action_id) == ([True], "done", "Stopped.", None)
    assert "was not recorded" in caplog.text


def test_run_first_records_after_it_ran_and_still_wants_confirmation(database: OwnDatabase) -> None:
    runner = ActionRunner(database, _STOP)

    def function() -> str:
        assert database.recent_actions() == []
        return "Stopped."

    assert runner.run_first(_WHO, "test.stop", "x", {}, function, confirmed=True).status == "done"
    refused = runner.run_first(_WHO, "test.stop", "x", {}, function)

    assert refused.status == "refused"
    assert [action.status for action in database.recent_actions()] == ["refused", "done"]

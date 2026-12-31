"""The database pages: read only, names from the database, values as parameters (R3, R42)."""

# ruff: noqa: S608 - the tests build their own tables with odd names

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest

from src.dashboard import store
from src.dashboard.store import ROWS_A_PAGE, list_tables, read_table_page
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

    from src.dashboard.settings import Settings


ODD = "od d\"ta'ble <b>"
COLUMN = 'co"l; DROP'


def _database(path: Path, *statements: str | tuple[str, tuple[object, ...]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        for statement in statements:
            if isinstance(statement, str):
                connection.execute(statement)
            else:
                connection.execute(*statement)
    return path


def _quoted(name: str) -> str:
    doubled = name.replace('"', '""')
    return f'"{doubled}"'


@pytest.fixture
def odd(tmp_path: Path) -> Path:
    table, column = _quoted(ODD), _quoted(COLUMN)
    return _database(
        tmp_path / "odd.sqlite",
        f"CREATE TABLE {table} ({column} TEXT, amount REAL)",
        (f"INSERT INTO {table} VALUES (?, ?)", ('it\'s "quoted"', 10.0)),
        (f"INSERT INTO {table} VALUES (?, ?)", (None, None)),
        (f"INSERT INTO {table} VALUES (?, ?)", (b"\x00\x01\x02", 2.5)),
        (f"INSERT INTO {table} VALUES (?, ?)", ("account DU1234567 " + "y" * 500, 1.0)),
    )


def _texts(path: Path, table: str, **asked: object) -> list[list[str]]:
    page = read_table_page(path, table, **asked)  # type: ignore[arg-type]
    return [[cell.text for cell in row] for row in page.rows]


def test_odd_names_empty_binary_long_values_and_account_numbers(odd: Path) -> None:
    page = read_table_page(odd, ODD)

    assert page.columns == (COLUMN, "amount")
    assert page.newest_first
    assert [row[0].kind for row in page.rows] == ["text", "binary", "empty", "text"]
    assert page.rows[1][0].text == "binary data, 3 bytes"
    assert page.rows[0][0].text.startswith("account DU\u2026567 y")
    assert page.rows[0][0].text.endswith(" (cut)")
    assert len(page.rows[0][0].text) < 220
    assert [(t.name, t.rows) for t in list_tables(odd)] == [(ODD, 4)]


@pytest.mark.parametrize("value", ["' OR 1=1 --", '"; DROP TABLE x; --', "%", "_"])
def test_a_filter_value_with_sql_in_it_is_only_text(odd: Path, value: str) -> None:
    before = odd.read_bytes()

    assert _texts(odd, ODD, column=COLUMN, value=value) == []
    assert _texts(odd, ODD, column=COLUMN, value=value, contains=True) == []
    assert odd.read_bytes() == before


def test_filter_is_and_contains_look_at_what_is_shown(odd: Path) -> None:
    assert len(_texts(odd, ODD, column=COLUMN, value='it\'s "quoted"')) == 1
    assert len(_texts(odd, ODD, column=COLUMN, value="QUOTED", contains=True)) == 1
    assert len(_texts(odd, ODD, column="amount", value="10.0")) == 1
    assert len(_texts(odd, ODD, column=COLUMN, value="1234567", contains=True)) == 0
    assert len(_texts(odd, ODD, column=COLUMN, value="DU\u2026567", contains=True)) == 1


def test_names_that_are_not_in_the_database(odd: Path) -> None:
    with pytest.raises(LookupError):
        read_table_page(odd, "sqlite_master")
    with pytest.raises(ValueError, match="column"):
        read_table_page(odd, ODD, column="rowid", value="1")


def test_pages_of_rows_newest_first_also_without_row_numbers(tmp_path: Path) -> None:
    numbers = range(ROWS_A_PAGE + 1)
    path = _database(
        tmp_path / "many.sqlite",
        "CREATE TABLE plain (n INTEGER)",
        "CREATE TABLE keyed (k INTEGER PRIMARY KEY, n INTEGER) WITHOUT ROWID",
        "CREATE TABLE shadow (rowid TEXT, n INTEGER)",
        "CREATE VIEW seen AS SELECT n FROM plain",
        *(f"INSERT INTO plain VALUES ({n})" for n in numbers),
        *(f"INSERT INTO {table} VALUES ({n}, {n})" for table in ("keyed", "shadow") for n in numbers),
    )

    for table in ("plain", "keyed", "shadow"):
        first = read_table_page(path, table)
        assert first.rows[0][-1].text == str(ROWS_A_PAGE)
        assert first.more
        second = read_table_page(path, table, page=2)
        assert [row[-1].text for row in second.rows] == ["0"]
        assert not second.more
    assert len(read_table_page(path, "seen").rows) == ROWS_A_PAGE


def test_secret_columns_and_settings_are_left_out(tmp_path: Path) -> None:
    path = _database(
        tmp_path / "s.sqlite",
        "CREATE TABLE settings (key TEXT, value TEXT)",
        "CREATE TABLE logins (name TEXT, api_token TEXT)",
        "INSERT INTO settings VALUES ('theme', 'dark'), ('bot_token', 'abc123')",
        "INSERT INTO logins VALUES ('a', 'abc123')",
    )

    assert _texts(path, "settings") == [["bot_token", "not shown"], ["theme", "dark"]]
    assert _texts(path, "logins") == [["a", "not shown"]]
    assert _texts(path, "settings", column="value", value="abc123") == []
    with pytest.raises(ValueError, match="column"):
        read_table_page(path, "logins", column="api_token", value="abc123")


def test_a_count_that_takes_too_long_is_not_waited_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _database(
        tmp_path / "big.sqlite",
        "CREATE TABLE t (n INTEGER)",
        "INSERT INTO t WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 200000) SELECT n FROM c",
    )
    monkeypatch.setattr(store, "_COUNT_SECONDS", -1.0)
    monkeypatch.setattr(store, "_QUERY_SECONDS", -1.0)

    [facts] = list_tables(path)
    page = read_table_page(path, "t", column="n", value="nothing")

    assert (facts.rows, facts.about) == (200000, True)
    assert page.problem is not None
    assert "too long" in page.problem


def test_reading_leaves_a_database_open_to_its_writer(odd: Path) -> None:
    with closing(sqlite3.connect(odd)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        read_table_page(odd, ODD)
        list_tables(odd)
        with writer:
            writer.execute(f"INSERT INTO {_quoted(ODD)} VALUES ('new', 1)")

    assert _texts(odd, ODD)[0][0] == "new"


def _address(**params: object) -> str:
    return "/system/databases?" + urlencode(params)


def test_pages(client: TestClient, settings: Settings, workspace: Path) -> None:
    account = settings.accounts[0]
    make_databases(account.state_db, account.audit_db)
    _database(account.state_db, f"CREATE TABLE {_quoted(ODD)} (x TEXT)", f"INSERT INTO {_quoted(ODD)} VALUES ('<img>')")
    (workspace / "research").mkdir()
    (workspace / "research" / "strategy_registry.sqlite").write_bytes(b"this is no database" * 100)
    (workspace / "data" / ".live_state.token").write_text("the-secret-token")

    listed = client.get("/system/databases").text
    table = client.get(_address(file="paper-state", table=ODD)).text
    filtered = client.get(_address(file="paper-state", table="strategy_positions", column="symbol", text="SYM1")).text
    broken = client.get(_address(file="research", table="t"))
    missing = client.get(_address(file="live-state", table="t"))

    assert "strategy_positions" in listed
    assert "3 rows" in listed
    assert "This file cannot be read" in listed
    assert "Not there yet." in listed
    assert "od d&#34;ta&#39;ble &lt;b&gt;" in listed
    assert "&lt;img&gt;" in table
    assert "<img>" not in table
    assert "SYM1" in filtered
    assert "SYM0" not in filtered
    assert (broken.status_code, missing.status_code) == (200, 200)
    assert "cannot be read" in broken.text
    assert "not there yet" in missing.text
    assert "the-secret-token" not in listed
    assert not (workspace / "data" / "live" / "live_state.sqlite").exists()


@pytest.mark.parametrize(
    ("params", "status"),
    [
        ({"file": "../config/config.yaml", "table": "t"}, 404),
        ({"file": "/etc/passwd", "table": "t"}, 404),
        ({"file": "unknown-state", "table": "t"}, 404),
        ({"table": "t"}, 404),
        ({"file": "paper-state", "table": "nothing"}, 404),
        ({"file": "paper-state", "table": "session_state", "column": "nothing"}, 400),
        ({"file": "paper-state", "table": "session_state", "how": "like"}, 400),
        ({"file": "paper-state", "table": "session_state", "page": "0"}, 400),
        ({"file": "paper-state", "table": "session_state", "page": "x"}, 400),
    ],
)
def test_wrong_addresses(client: TestClient, settings: Settings, params: dict[str, str], status: int) -> None:
    make_databases(settings.accounts[0].state_db, settings.accounts[0].audit_db)

    assert client.get(_address(**params)).status_code == status

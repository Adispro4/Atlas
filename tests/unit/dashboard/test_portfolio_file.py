"""Writing the portfolio file: what it keeps, what it refuses, and what stays as it was."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from src.core.errors import ConfigurationError
from src.core.portfolio import LIMITS, Portfolio, PortfolioEntry, read_portfolio
from src.core.releases import ReleaseStore
from src.dashboard import portfolio_file
from src.dashboard.actions import ActionRefused
from src.dashboard.own_db import OwnDatabase
from src.dashboard.portfolio_file import PortfolioFile, to_text
from src.dashboard.settings import load_settings
from tests.unit.dashboard.trading_helpers import add_order, release, sql, write_accounts
from tests.unit.dashboard.workspace import make_databases, write_yaml


if TYPE_CHECKING:
    from src.dashboard.settings import Account


_REPOSITORY = Path(__file__).resolve().parents[3]


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Account:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path, ("trend", "other", "on", "no"))
    return load_settings(tmp_path / "config" / "dashboard.yaml").accounts[0]


@pytest.fixture
def database(tmp_path: Path) -> OwnDatabase:
    return OwnDatabase(tmp_path / "data" / "dashboard.sqlite")


@pytest.fixture
def file(account: Account, database: OwnDatabase) -> PortfolioFile:
    return PortfolioFile(account, database)


def _text(account: Account) -> str:
    assert account.portfolio_file is not None
    return account.portfolio_file.read_text(encoding="utf-8")


def test_add_and_drop_keep_the_order_the_limits_and_every_version(
    file: PortfolioFile, account: Account, database: OwnDatabase
) -> None:
    before = _text(account)

    assert "a weight of 25.00%" in file.add("other", 0.25, file.read().stamp, "operator")
    after = _text(account)
    file.drop("trend", file.read().stamp, "operator")

    assert list(file.read().portfolio.strategies) == ["other"]
    assert file.read().portfolio.risk == {"initial_equity": 100000}
    newest, first = database.config_changes(file.path)  # type: ignore[arg-type]
    assert (first.who, first.what) == ("operator", "other was added with a weight of 0.25")
    assert (first.before, first.after) == (before, after)
    assert (newest.what, newest.before) == ("trend was taken out", after)
    assert newest.after == _text(account)


def test_names_that_yaml_reads_as_truth_values(file: PortfolioFile) -> None:
    for name in ("on", "no"):
        file.add(name, 0.1, file.read().stamp, "operator")

    assert list(file.read().portfolio.strategies) == ["trend", "on", "no"]


def test_every_limit_survives_being_written(tmp_path: Path) -> None:
    risk = dict(zip(LIMITS, (78000, 7800.5, 5.0, 39000, 19500, 100, 30.0, None, 2.0), strict=True))
    meant = Portfolio(strategies={"on": PortfolioEntry(weight=0.1), "no": PortfolioEntry(weight=0.000001)}, risk=risk)
    path = tmp_path / "written.yaml"

    path.write_text(to_text(meant, "paper"), encoding="utf-8")

    assert read_portfolio(path) == meant
    assert list(read_portfolio(path).strategies) == ["on", "no"]


def test_an_empty_portfolio_without_limits(tmp_path: Path) -> None:
    path = tmp_path / "written.yaml"
    path.write_text(to_text(Portfolio(), "paper"), encoding="utf-8")

    assert read_portfolio(path) == Portfolio()


def test_the_shipped_file_says_the_same_after_being_written(tmp_path: Path) -> None:
    shipped = read_portfolio(_REPOSITORY / "config" / "portfolio_paper.yaml")
    path = tmp_path / "written.yaml"

    path.write_text(to_text(shipped, "paper"), encoding="utf-8")

    assert read_portfolio(path) == shipped
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["risk"] == shipped.risk


def _refused(file: PortfolioFile, database: OwnDatabase, account: Account, words: str, *args: object) -> None:
    before = _text(account)
    with pytest.raises(ActionRefused, match=words):
        file.add(*args)  # type: ignore[arg-type]
    assert _text(account) == before
    assert database.config_changes(account.portfolio_file) == []  # type: ignore[arg-type]


def test_a_file_that_changed_since_the_page_was_loaded(
    file: PortfolioFile, database: OwnDatabase, account: Account
) -> None:
    stamp = file.read().stamp
    account.portfolio_file.write_text(_text(account) + "# changed by hand\n", encoding="utf-8")  # type: ignore[union-attr]

    _refused(file, database, account, "has changed since this page was loaded", "other", 0.1, stamp, "operator")
    with pytest.raises(ActionRefused, match="has changed"):
        file.drop("trend", stamp, "operator")


@pytest.mark.parametrize(
    ("name", "weight", "words"),
    [
        ("trend", 0.1, "in the portfolio already"),
        ("ghost", 0.1, "no release ghost"),
        ("other", 0.0, "more than 0%"),
        ("other", 1.01, "at most 100%"),
        ("other", float("nan"), "more than 0%"),
        ("other", 0.8, "stays as it was"),  # with the 25% that there are it is more than 100%
    ],
)
def test_what_cannot_be_added(
    file: PortfolioFile, database: OwnDatabase, account: Account, name: str, weight: float, words: str
) -> None:
    _refused(file, database, account, words, name, weight, file.read().stamp, "operator")


def test_weights_may_add_up_to_exactly_all(file: PortfolioFile) -> None:
    file.add("other", 0.75, file.read().stamp, "operator")

    assert file.read().portfolio.strategies["other"].weight == 0.75


def test_a_retired_release(file: PortfolioFile, database: OwnDatabase, account: Account) -> None:
    ReleaseStore(account.releases_db).retire("other", "no longer wanted")

    _refused(file, database, account, "no release other", "other", 0.1, file.read().stamp, "operator")


def test_a_release_that_was_changed_in_the_database(
    file: PortfolioFile, database: OwnDatabase, account: Account
) -> None:
    sql(account.releases_db, "UPDATE strategy_releases SET fingerprint = 'x' WHERE name = 'other'")

    _refused(file, database, account, "was changed after its promotion", "other", 0.1, file.read().stamp, "operator")


def test_releases_that_cannot_be_read(file: PortfolioFile, database: OwnDatabase, account: Account) -> None:
    account.releases_db.write_bytes(b"not a database " * 500)

    _refused(file, database, account, "cannot be read", "other", 0.1, file.read().stamp, "operator")


def test_taking_out_what_is_not_there(file: PortfolioFile) -> None:
    with pytest.raises(ActionRefused, match="not in the portfolio"):
        file.drop("other", file.read().stamp, "operator")


def test_a_strategy_that_holds_a_position_or_has_an_order_stays(file: PortfolioFile, account: Account) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    add_order(account.audit_db, "trend", status="FILLED")  # makes the table that the execution manager makes
    now = "2026-03-02T10:00:00+00:00"
    sql(
        account.state_db,
        "INSERT INTO strategy_positions (strategy_name, symbol, side, quantity, avg_entry_price, entry_time, "
        "last_update_time) VALUES ('trend', 'AAPL', 'long', 10, 100, ?, ?)",
        now,
        now,
    )
    with pytest.raises(ActionRefused, match="still has 10 AAPL"):
        file.drop("trend", file.read().stamp, "operator")

    sql(account.state_db, "DELETE FROM strategy_positions")
    add_order(account.audit_db, "trend", order_id=2)
    with pytest.raises(ActionRefused, match="an order at IBKR"):
        file.drop("trend", file.read().stamp, "operator")

    sql(account.audit_db, "UPDATE order_audit SET status = 'FILLED'")
    assert "no longer in the portfolio" in file.drop("trend", file.read().stamp, "operator")


def test_databases_that_cannot_be_read_keep_a_strategy_in(file: PortfolioFile, account: Account) -> None:
    account.state_db.parent.mkdir(parents=True, exist_ok=True)
    account.state_db.write_bytes(b"not a database " * 500)

    with pytest.raises(ActionRefused, match="nobody knows"):
        file.drop("trend", file.read().stamp, "operator")


def test_a_write_that_fails_changes_nothing(
    file: PortfolioFile, database: OwnDatabase, account: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_self: Path, _target: Path) -> None:
        raise OSError("disk full")

    stamp = file.read().stamp
    monkeypatch.setattr(Path, "replace", fail)

    _refused(file, database, account, "stays as it was. Disk full", "other", 0.1, stamp, "operator")
    assert list(account.portfolio_file.parent.glob(".*.new")) == []  # type: ignore[union-attr]


def test_the_version_before_is_saved_before_the_file_changes(
    file: PortfolioFile, database: OwnDatabase, account: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _text(account)
    kept: list[str] = []
    real = Path.replace

    def look_first(self: Path, target: Path) -> Path:
        kept.extend(change.before for change in database.config_changes(target))
        return real(self, target)

    monkeypatch.setattr(Path, "replace", look_first)

    file.add("other", 0.1, file.read().stamp, "operator")

    assert kept == [before]


def test_a_file_that_another_program_reads_for_a_moment_is_tried_again(
    file: PortfolioFile, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.replace
    tries: list[int] = []

    def locked_twice(self: Path, target: Path) -> Path:
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("in use")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", locked_twice)
    monkeypatch.setattr(portfolio_file.time, "sleep", lambda _: None)

    file.add("other", 0.1, file.read().stamp, "operator")

    assert len(tries) == 3


def test_a_change_under_way_keeps_a_second_one_out(
    file: PortfolioFile, account: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(portfolio_file, "_LOCK_SECONDS", 0.0)
    assert account.portfolio_file is not None

    with portfolio_file._locked(account.portfolio_file), pytest.raises(ActionRefused, match="Another change"):
        file.add("other", 0.1, file.read().stamp, "operator")


def test_a_file_with_an_error_is_left_alone(file: PortfolioFile, account: Account) -> None:
    account.portfolio_file.write_text("strategies: [", encoding="utf-8")  # type: ignore[union-attr]

    with pytest.raises(ConfigurationError, match="not valid YAML"):
        file.read()
    stamp = portfolio_file._stamp(account.portfolio_file)  # type: ignore[arg-type]
    with pytest.raises(ActionRefused, match="stays as it was"):
        file.add("other", 0.1, stamp, "operator")
    assert _text(account) == "strategies: ["


def test_a_full_database_of_the_dashboard_leaves_the_file(
    file: PortfolioFile, database: OwnDatabase, account: Account
) -> None:
    with closing(sqlite3.connect(database.path)) as connection, connection:
        connection.execute("DROP TABLE config_changes")
    before = _text(account)

    with pytest.raises(ActionRefused, match="stays as it was, because the change could not be recorded"):
        file.add("other", 0.1, file.read().stamp, "operator")
    assert _text(account) == before


def test_the_live_account_takes_no_release(tmp_path: Path, account: Account, database: OwnDatabase) -> None:
    write_yaml(tmp_path / "live_portfolio.yaml", {"strategies": {}})
    live = type(account)(**{**vars(account), "mode": "live", "portfolio_file": tmp_path / "live_portfolio.yaml"})
    file = PortfolioFile(live, database)
    ReleaseStore(account.releases_db).add(release("real", level="live"))

    with pytest.raises(ActionRefused, match="not built yet"):
        file.add("real", 0.1, file.read().stamp, "operator")


def test_an_account_without_a_portfolio_file(account: Account, database: OwnDatabase) -> None:
    file = PortfolioFile(type(account)(**{**vars(account), "portfolio_file": None}), database)

    assert file.path is None
    with pytest.raises(ConfigurationError, match="names no portfolio file"):
        file.read()
    with pytest.raises(ActionRefused, match="names no portfolio file"):
        file.add("other", 0.1, "", "operator")

"""From paper to live: every missing criterion refuses it, in the command itself (R23, R72)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.backtest import live_promotion
from src.backtest.live_promotion import examine_for_live, promote_to_live
from src.backtest.promotion import promote, recheck, retire
from src.core.config import SystemConfig
from src.core.drift import Expected, Level
from src.core.incident_checks import Check, Finding, key_of
from src.core.releases import ReleaseError, ReleaseStore, why_no_entries
from src.dashboard.own_db import NewFinding, OwnDatabase
from src.execution.state.drift_records import DDLS, DriftRecords, Session
from tests.unit.backtest.test_promotion import (
    account,
    ready,
    settings,
    with_parameters,
)
from tests.unit.backtest.test_promotion import folder as _folder
from tests.unit.backtest.test_strategy_runs import SINGLE, TODAY, Folder, buyer


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


folder = _folder
LAST = date(2026, 3, 13)


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=False):
        yield


@dataclass
class Accounts:
    """A paper and a live account, and a release that has done well on paper."""

    folder: Folder
    paper: SystemConfig
    live: SystemConfig
    dashboard: OwnDatabase
    release_id: str

    def go(self, **values: Any) -> Any:
        release_id = values.pop("release_id", self.release_id)
        live = values.pop("live", self.live)
        return promote_to_live(live, self.paper, "buyer", self.dashboard.path, release_id=release_id, **values)

    def compared(self, days: int = 30, trades: int = 16, last: date = LAST, differences: Any = ()) -> None:
        self.dashboard.save_comparison(
            account="paper",
            strategy="buyer",
            release_id=self.release_id,
            first_day="2026-01-02",
            last_day=last.isoformat(),
            bars_day=last.isoformat(),
            run_id="replay",
            counts={"days": days, "trades": trades},
            differences=list(differences),
        )

    def measured(self, day: date = LAST, **values: Any) -> None:
        with closing(sqlite3.connect(self.paper.storage.live_state_db)) as connection, connection:
            session = Session(day, 1000.0, {}, **({"limits": (0.1, 0.2)} | values))
            DriftRecords(connection).add_session("buyer", self.release_id, session)

    def live_config(self, **sections: dict[str, Any]) -> SystemConfig:
        raw = self.live.model_dump(mode="json")
        for name, changed in sections.items():
            raw[name] |= changed
        return SystemConfig.model_validate(raw)


@pytest.fixture
def accounts(folder: Folder, tmp_path: Path) -> Accounts:
    paper = settings(folder)
    account(folder)
    release = promote(paper, ready(folder), "buyer")
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        expected = Expected([0.001] * 100, (0, 5), 5.0)
        connection.execute("UPDATE strategy_releases SET expected = ?", (expected.to_json(),))
    with closing(sqlite3.connect(folder.root / "state.sqlite")) as connection, connection:
        for statement in DDLS:
            connection.execute(statement)
    raw = paper.model_dump(mode="json")
    raw["ibkr"]["trading_mode"] = "live"
    raw["storage"] |= {"live_state_db": str(tmp_path / "live.sqlite"), "audit_db": str(tmp_path / "live_audit.sqlite")}
    raw["promotion"]["allow_live"] = True
    made = Accounts(
        folder,
        paper,
        SystemConfig.model_validate(raw),
        OwnDatabase(tmp_path / "dashboard.sqlite"),
        release.release_id,
    )
    made.compared()
    made.measured(date(2026, 3, 12), begins=True)
    made.measured()
    return made


def difference(**values: Any) -> dict[str, Any]:
    base = {"day": "2026-03-10", "symbol": "AAA", "kind": "fill", "title": "another price", "text": "It paid more."}
    return base | {"explained": False, "cause": None, "follows": None} | values


def incident(accounts: Accounts, day: str, check: Check, strategy: str, kind: str = "x", symbol: str = "AAA") -> int:
    found = Finding(check, kind, strategy, symbol, serious=False, expected="", happened="", why="", action="")
    accounts.dashboard.save_report(
        "paper",
        day,
        [NewFinding(key_of(found, date.fromisoformat(day)), check.value, strategy, symbol, False, "", "", "", "", [])],
        judged=[],
        notes=[],
        complete=True,
    )
    return accounts.dashboard.incidents("paper")[0].id


def test_the_same_release_goes_live(accounts: Accounts) -> None:
    release = accounts.go(note="looks good")

    assert (release.release_id, release.level, release.note) == (accounts.release_id, "live", "looks good")
    assert [(stage["name"], stage["passed"]) for stage in release.stages] == [
        ("trading days", True),
        ("matching trades", True),
        ("like the backtest", True),
        ("incidents", True),
        ("as expected", True),
    ]
    assert ReleaseStore.of(accounts.paper).get("buyer").release_id == accounts.release_id
    assert why_no_entries(ReleaseStore.of(accounts.live), release, accounts.live) is None
    with pytest.raises(ReleaseError, match="is in use in the live account already"):
        accounts.go()


def test_it_is_switched_off_until_the_operator_enables_it(accounts: Accounts) -> None:
    with pytest.raises(ReleaseError, match="going live is switched off"):
        accounts.go(live=accounts.live_config(promotion={"allow_live": False}))
    assert ReleaseStore.of(accounts.live).names() == []


def test_everything_that_is_missing_is_said_at_once(accounts: Accounts) -> None:
    accounts.compared(days=12, trades=1, differences=[difference()])
    incident(accounts, "2026-03-12", Check.LOG, "")
    accounts.measured(level=Level.LOOK, signs=["its fills cost more"])

    with pytest.raises(ReleaseError) as refused:
        accounts.go()
    for text in (
        "12 of 30 trading days",
        "1 of 16 complete trades",
        "1 difference from the backtest without an explanation",
        "1 incident open",
        "its fills cost more",
    ):
        assert text in str(refused.value)
    assert ReleaseStore.of(accounts.live).names() == []


def test_a_difference_counts_until_its_incident_is_solved(accounts: Accounts) -> None:
    later = difference(day="2026-03-11", follows="2026-03-10")
    accounts.compared(differences=[difference(), difference(symbol="BBB", explained=True), later])
    number = incident(accounts, "2026-03-10", Check.BACKTEST, "buyer", "fill-another price")
    with pytest.raises(ReleaseError, match="1 difference from the backtest"):
        accounts.go()

    accounts.dashboard.solve_incident(number)
    assert accounts.go().level == "live"


def test_an_incident_of_another_strategy_or_a_solved_one_does_not_count(accounts: Accounts) -> None:
    incident(accounts, "2026-03-11", Check.LOG, "other")
    assert accounts.go().level == "live"


def test_a_comparison_that_is_behind_or_failed(accounts: Accounts) -> None:
    for day in (16, 17):
        accounts.measured(date(2026, 3, day))
    with pytest.raises(ReleaseError, match="compared with the backtest only until 2026-03-13"):
        accounts.go()
    accounts.dashboard.save_comparison_problem(
        account="paper", strategy="buyer", release_id=accounts.release_id, bars_day="2026-03-17", problem="No prices."
    )
    with pytest.raises(ReleaseError, match=r"comparison with the backtest is missing: No prices\."):
        accounts.go()


@pytest.mark.parametrize(
    ("sql", "text"),
    [
        ("DELETE FROM drift_sessions", "has not measured it yet"),
        ("UPDATE drift_sessions SET look_limit = NULL", "too few unseen days"),
        ("UPDATE drift_sessions SET level = 1, signs = '[]'", "it has fallen further"),
        ("UPDATE drift_sessions SET session_date = '2026-03-02'", "has not measured it since 2026-03-02"),
        (
            "INSERT INTO drift_prompts (strategy_name, release_id, raised_at, session_date, level, reason) "
            "SELECT strategy_name, release_id, '', '', 1, '' FROM drift_sessions LIMIT 1",
            "is not answered yet",
        ),
        ("DROP TABLE drift_sessions", "cannot be read"),
    ],
)
def test_the_drift_check_must_be_as_expected(accounts: Accounts, sql: str, text: str) -> None:
    with closing(sqlite3.connect(accounts.paper.storage.live_state_db)) as connection, connection:
        connection.execute(sql)
    with pytest.raises(ReleaseError, match=text):
        accounts.go()


def test_without_the_dashboard_nothing_was_compared(accounts: Accounts) -> None:
    accounts.dashboard.path.unlink()
    with pytest.raises(ReleaseError, match="the dashboard has not run yet"):
        accounts.go()


def test_the_release_that_was_looked_at_is_the_one_that_goes(
    accounts: Accounts, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ReleaseError, match=f"is release {accounts.release_id} on paper now, not older"):
        accounts.go(release_id="older")

    def repeated(*_: Any) -> None:
        store = ReleaseStore.of(accounts.paper)
        with closing(sqlite3.connect(accounts.folder.database)) as connection, connection:
            connection.execute("UPDATE strategy_releases SET release_id = 'newer'")
        assert store.get_id("buyer") == "newer"

    monkeypatch.setattr(live_promotion, "recheck_form", repeated)
    with pytest.raises(ReleaseError, match="another release of buyer was promoted to paper meanwhile"):
        accounts.go()
    assert ReleaseStore.of(accounts.live).names() == []


def test_the_settings_of_the_live_account_must_give_the_same_trades(accounts: Accounts) -> None:
    other = accounts.live_config(risk={"entry_collar_pct": 0.1})
    found = examine_for_live(other, accounts.paper, "buyer", accounts.dashboard.path)
    assert found.changed == ["risk.entry_collar_pct is 0.1 and was 2.0"]
    with pytest.raises(ReleaseError, match="another result with the code and settings of the live account"):
        accounts.go(live=other)
    assert ReleaseStore.of(accounts.live).names() == []


def test_two_accounts_that_are_not_a_pair(accounts: Accounts) -> None:
    storage = {"live_state_db": accounts.paper.storage.live_state_db}
    for live, text in (
        (accounts.paper, "got those of paper and paper"),
        (accounts.live_config(storage=storage), "share a database"),
        (accounts.live_config(storage={"strategy_registry_db": "elsewhere.sqlite"}), "from different databases"),
    ):
        with pytest.raises(ReleaseError, match=text):
            accounts.go(live=live)


def test_a_position_that_the_new_release_would_not_look_after(accounts: Accounts) -> None:
    accounts.go()
    folder = accounts.folder
    for file, table in (
        (accounts.live.storage.live_state_db, "strategy_positions (strategy_name TEXT, symbol TEXT, quantity REAL)"),
        (accounts.live.storage.audit_db, "order_audit (strategy_name TEXT, status TEXT)"),
    ):
        with closing(sqlite3.connect(file)) as connection, connection:
            connection.execute(f"CREATE TABLE {table}")
            if "positions" in table:
                connection.execute("INSERT INTO strategy_positions VALUES ('buyer', 'AAA', 5)")
    with pytest.raises(ReleaseError, match="still has 5 AAA"):
        retire(accounts.live, "buyer", "enough")

    folder.write_strategy("other", with_parameters(SINGLE).replace("buyer", "other").replace("Buyer", "Other"))
    newer = promote(accounts.paper, ready(folder, buyer(name="other", symbol="BBB")), "other", name="buyer")
    found = examine_for_live(accounts.live, accounts.paper, "buyer", accounts.dashboard.path)
    assert found.release.release_id == newer.release_id
    assert any("which the new release would not look after" in text for text in found.problems)
    assert not found.evidence.complete, "a new version begins its paper step again"


def test_promote_and_recheck_know_their_account(accounts: Accounts) -> None:
    with pytest.raises(ReleaseError, match="this is the config of the live account"):
        promote(accounts.live, "any", "buyer")
    with pytest.raises(ReleaseError, match="for paper trading only"):
        recheck(accounts.live, "buyer")
    accounts.go()
    assert recheck(accounts.live, "buyer") is None


def test_the_figures_are_kept_as_text(accounts: Accounts) -> None:
    accounts.go()
    with closing(sqlite3.connect(accounts.folder.database)) as connection:
        [(stages,)] = connection.execute("SELECT stages FROM live_releases")
    assert json.loads(stages)[0]["text"] == "30 of 30 trading days on paper"

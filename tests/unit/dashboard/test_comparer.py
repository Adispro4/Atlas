"""The comparison with the backtest in the dashboard: when it is queued, what is kept, and what the pages say (R50)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from src.backtest.strategy_runs import RunStore
from src.core import compare_rows
from src.core.compare_rows import Replay
from src.core.live_compare import FillRow, OrderRow, Records, SignalRow
from src.core.releases import ReleaseError, ReleaseStore
from src.dashboard import comparer as comparer_module
from src.dashboard.actions import ActionRefused
from src.dashboard.app import create_app
from src.dashboard.comparer import LOOK_SECONDS, Comparer
from src.dashboard.comparison_view import comparison_card, open_differences
from src.dashboard.jobs import REPLAY, JobStatus
from src.dashboard.own_db import NewFinding, OwnDatabase
from src.dashboard.settings import load_settings
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.step_helpers import text_of
from tests.unit.dashboard.trading_helpers import live_comparison, release, write_accounts, write_live
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


DAY = date(2026, 3, 2)
RUN = "0123456789ab"


class Queue:
    """The part of ``JobQueue`` that the comparer uses. Nothing runs."""

    def __init__(self) -> None:
        self.jobs: dict[int, Any] = {}

    def add(self, kind: str, title: str, arguments: list[str], action_id: int | None) -> int:
        number = len(self.jobs) + 1
        self.jobs[number] = SimpleNamespace(
            id=number,
            kind=kind,
            title=title,
            arguments=tuple(arguments),
            status=JobStatus.QUEUED,
            run_id=None,
            error=None,
            action_id=action_id,
        )
        return number

    def get(self, number: int) -> Any:
        return self.jobs.get(number)

    def active(self) -> list[Any]:
        return [job for job in self.jobs.values() if job.status is JobStatus.RUNNING]

    def queued(self) -> list[Any]:
        return [job for job in self.jobs.values() if job.status is JobStatus.QUEUED]

    def end(self, number: int, status: JobStatus = JobStatus.FINISHED, error: str | None = None) -> None:
        self.jobs[number].status = status
        self.jobs[number].run_id = "replay1" if status is JobStatus.FINISHED else None
        self.jobs[number].error = error


class World:
    """What the comparer reads, as far as these tests need it."""

    def __init__(self) -> None:
        self.newest: date | None = DAY
        self.traded = True
        self.backtest_wanted = 10
        self.broken: Exception | None = None

    def past(self, name: str, release_id: str, *_args: object, **_kwargs: object) -> Any:
        if not self.traded:
            msg = f"{name} has not traded yet"
            raise ReleaseError(msg)
        return SimpleNamespace(start=DAY, positions=[])

    def records(self, wanted: int) -> Records:
        return Records(
            [SignalRow(DAY, "AAPL", Decimal(wanted), "submitted")],
            [OrderRow(DAY, "AAPL", "BUY", Decimal(wanted))],
            [FillRow(DAY, "AAPL", "BUY", Decimal(wanted), Decimal(100))],
        )

    def replay(self, _database: Path, run_id: str, _name: str) -> Replay:
        if self.broken is not None:
            raise self.broken
        return Replay(self.records(self.backtest_wanted), "trend-1", DAY, 1, Decimal("0.0002"))


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path, releases=())
    # A run has 12 hexadecimal characters, which the pages check.
    ReleaseStore(tmp_path / "research" / "strategy_registry.sqlite").add(replace(release("trend"), run_id=RUN))
    return tmp_path


@pytest.fixture
def web(workspace: Path) -> TestClient:
    return TestClient(create_app(load_settings(workspace / "config" / "dashboard.yaml")), base_url=BASE_URL)


@pytest.fixture
def board(web: TestClient) -> Dashboard:
    result: Dashboard = web.app.state.dashboard  # type: ignore[attr-defined]
    return result


@pytest.fixture
def account(board: Dashboard) -> Account:
    result = board.trading["paper"].account
    make_databases(result.state_db, result.audit_db, positions=0)
    return result


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(comparer_module, "read_traded_past", world.past)
    monkeypatch.setattr(comparer_module, "_newest_bar", lambda _config, _symbols: world.newest)
    monkeypatch.setattr(compare_rows, "read_replay", world.replay)
    monkeypatch.setattr(compare_rows, "read_live", lambda *_args, **_kwargs: world.records(10))
    monkeypatch.setattr(compare_rows, "read_profit", lambda *_args, **_kwargs: {"GBP": {"live": 5.0, "backtest": 6.0}})
    return world


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def comparer(board: Dashboard, queue: Queue, clock: Clock | None = None) -> Comparer:
    return Comparer({"paper": board.trading["paper"]}, queue, board.database, clock=clock or Clock())  # type: ignore[arg-type]


def stored(board: Dashboard) -> list[Any]:
    return board.database.comparisons("paper", "trend-1")


def test_a_new_day_queues_one_replay_with_the_config_of_the_account(
    board: Dashboard, account: Account, world: World
) -> None:
    queue, clock = Queue(), Clock()
    work = comparer(board, queue, clock)

    work.tick()
    work.tick()
    clock.now += LOOK_SECONDS
    work.tick()

    [job] = queue.jobs.values()
    assert job.kind == REPLAY.name
    assert job.arguments == (f"--config={account.config_path}", "replay", "trend", "--only-newest", "--json")


def test_it_looks_only_every_ten_minutes(board: Dashboard, account: Account, world: World) -> None:
    world.newest = None
    queue, clock = Queue(), Clock()
    work = comparer(board, queue, clock)
    work.tick()

    world.newest = DAY
    clock.now += LOOK_SECONDS - 1
    work.tick()
    assert queue.jobs == {}

    clock.now += 1
    work.tick()
    assert len(queue.jobs) == 1


@pytest.mark.parametrize("why", ["not traded", "no bars", "bars end before", "morning run"])
def test_when_nothing_is_queued(
    board: Dashboard, account: Account, world: World, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    world.traded = why != "not traded"
    world.newest = {"no bars": None, "bars end before": DAY - timedelta(days=1)}.get(why, DAY)
    if why == "morning run":
        view = SimpleNamespace(live=SimpleNamespace(busy_until=DAY))
        monkeypatch.setattr(board.trading["paper"], "look", lambda *_args, **_kwargs: view)
    queue = Queue()

    comparer(board, queue).look()

    assert queue.jobs == {}


def test_the_finished_replay_is_compared_and_kept(board: Dashboard, account: Account, world: World) -> None:
    world.backtest_wanted = 12
    queue = Queue()
    work = comparer(board, queue)
    work.look()
    work.collect()
    assert stored(board) == []  # still waiting

    queue.end(1)
    work.collect()

    [found] = stored(board)
    assert (found.first_day, found.last_day, found.run_id, found.problem) == (
        "2026-03-02",
        "2026-03-02",
        "replay1",
        None,
    )
    assert found.counts["differences"] == 1
    assert found.counts["profit"]["GBP"] == {"live": 5.0, "backtest": 6.0}
    assert [item["title"] for item in found.differences] == ["another signal"]
    assert open_differences(board, account) == ["trend: 1 difference from its backtest"]


def test_the_same_day_is_not_compared_twice_and_a_new_one_is(board: Dashboard, account: Account, world: World) -> None:
    queue = Queue()
    work = comparer(board, queue)
    work.look()
    queue.end(1)
    work.collect()

    again = comparer(board, queue)  # as after a restart of the dashboard
    again.look()
    assert len(queue.jobs) == 1

    world.newest = DAY + timedelta(days=1)
    again.look()
    assert len(queue.jobs) == 2
    assert open_differences(board, account) == []


@pytest.mark.parametrize("how", ["failed", "unreadable"])
def test_a_failure_is_shown_and_tried_again_only_after_new_bars_or_a_restart(
    board: Dashboard, account: Account, world: World, how: str
) -> None:
    queue = Queue()
    work = comparer(board, queue)
    work.look()
    if how == "failed":
        queue.end(1, JobStatus.FAILED, "there are no prices of AAPL")
    else:
        world.broken = sqlite3.OperationalError("database is locked")
        queue.end(1)
    work.collect()

    [found] = stored(board)
    assert found.first_day is None
    assert found.problem is not None
    assert ("no prices" if how == "failed" else "locked") in found.problem
    work.look()
    assert len(queue.jobs) == 1
    comparer(board, queue).look()
    assert len(queue.jobs) == 2


def test_a_replay_queued_before_a_restart_is_followed_and_not_queued_twice(
    board: Dashboard, account: Account, world: World
) -> None:
    queue = Queue()
    comparer(board, queue).look()

    work = comparer(board, queue)
    work.look()
    assert len(queue.jobs) == 1
    queue.end(1)
    work.collect()
    assert len(stored(board)) == 1


def test_the_button(board: Dashboard, account: Account, world: World) -> None:
    queue = Queue()
    work = comparer(board, queue)

    assert "queued as run 1" in work.request("paper", "trend", action_id=7)
    assert queue.jobs[1].action_id == 7
    with pytest.raises(ActionRefused, match="waiting or running"):
        work.request("paper", "trend")
    with pytest.raises(ActionRefused, match="dry run"):
        work.request("dry_run", "trend")
    with pytest.raises(ActionRefused, match="There is no release nothing"):
        work.request("paper", "nothing")

    queue.end(1)
    work.collect()
    assert "queued as run 2" in work.request("paper", "trend")  # also when nothing is new
    world.newest = None
    queue.end(2)
    work.collect()
    with pytest.raises(ActionRefused, match="do not reach"):
        work.request("paper", "trend")


def test_start_and_close_end_the_thread(board: Dashboard, world: World) -> None:
    work = comparer(board, Queue())

    work.start()
    thread = work._thread
    work.close()

    assert thread is not None
    assert not thread.is_alive()


# ── The database ─────────────────────────────────────────────────────────


def test_a_database_of_version_2_keeps_its_content_and_gets_comparisons(tmp_path: Path) -> None:
    path = tmp_path / "dashboard.sqlite"
    old = OwnDatabase(path)
    old.set_setting("theme", "dark")
    old.add_wish("a wish", "trend")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE comparisons")
        connection.execute("UPDATE schema_version SET version = 2")

    upgraded = OwnDatabase(path)

    assert upgraded.get_setting("theme") == "dark"
    assert [wish.text for wish in upgraded.wishes()] == ["a wish"]
    assert upgraded.comparisons("paper", "r1") == []
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT version FROM schema_version").fetchall() == [(3,)]


def test_a_problem_keeps_what_an_earlier_comparison_found(tmp_path: Path) -> None:
    database = OwnDatabase(tmp_path / "dashboard.sqlite")
    key = {"account": "paper", "strategy": "trend", "release_id": "r1"}
    database.save_comparison(
        **key,
        first_day="2026-03-02",
        last_day="2026-03-03",
        bars_day="2026-03-03",
        run_id="a",
        counts={"differences": 2},
        differences=[],
    )
    database.save_comparison_problem(**key, bars_day="2026-03-03", problem="it failed")

    [found] = database.comparisons("paper", "r1")

    assert (found.problem, found.first_day, found.counts) == ("it failed", "2026-03-02", {"differences": 2})


# ── The pages ────────────────────────────────────────────────────────────


def backtest_behind_the_release(database: Path, trades: int = 40) -> None:
    """The run behind the releases of these tests, over one year."""
    RunStore(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO backtest_runs (run_id, status, created_at, first_day, last_day, request, settings) "
            "VALUES (?, 'finished', '2026-01-01', '2025-01-01', '2025-12-31', '{}', '{}')",
            (RUN,),
        )
        connection.executemany(
            "INSERT INTO backtest_trades (run_id, number, strategy, symbol, exit_day) "
            "VALUES (?, ?, 'trend_following', 'AAPL', ?)",
            [(RUN, number, str(date(2025, 1, 1) + timedelta(days=number))) for number in range(trades)],
        )


def page(web: TestClient, path: str) -> str:
    response = web.get(path)
    assert response.status_code == 200, response.text
    return text_of(response.text)


def test_the_card_before_the_first_comparison(web: TestClient, account: Account) -> None:
    backtest_behind_the_release(account.releases_db)

    text = page(web, "/trading/paper/strategy/trend")

    assert "Against its backtest" in text
    assert "Not compared yet." in text
    assert "Atlas adds those of a day after its next morning run." in text
    assert "Trading days 0 of 30" in text
    assert "Matching trades 0 of 10" in text
    assert "Compare now" in text


def test_the_card_and_the_overview_with_a_difference(
    web: TestClient, board: Dashboard, account: Account, world: World
) -> None:
    backtest_behind_the_release(account.releases_db)
    world.backtest_wanted = 12
    queue = Queue()
    work = comparer(board, queue)
    work.look()
    queue.end(1)
    work.collect()

    text = page(web, "/trading/paper/strategy/trend")
    for words in (
        "From 2 Mar 2026 to 2 Mar 2026.",
        "Differences without a known reason 1",
        "AAPL: another signal",
        "Atlas wanted to hold 10 shares. The backtest wanted to hold 12 shares.",
        "What to look at:",
        "Profit in the backtest",
        "Open differences 1",
    ):
        assert words in text
    assert "trend: 1 difference from its backtest" in page(web, "/")
    assert "Against its backtest" in page(web, "/parts/trading/paper/strategy/trend")


def test_a_problem_is_on_the_card(web: TestClient, board: Dashboard, account: Account) -> None:
    board.database.save_comparison_problem(
        account="paper", strategy="trend", release_id="trend-1", bars_day="2026-03-02", problem="The replay failed."
    )

    text = page(web, "/trading/paper/strategy/trend")

    assert "The replay failed." in text
    assert f"the backtest behind the release, run {RUN}, is not there" in text


def test_a_dry_run_is_never_compared(board: Dashboard, account: Account) -> None:
    dry = SimpleNamespace(mode="dry_run")

    card = comparison_card(board, dry, "trend")  # type: ignore[arg-type]

    assert card.message is not None
    assert "never compared" in card.message
    assert not card.button


def test_the_button_of_the_page_is_recorded(web: TestClient, board: Dashboard, account: Account, world: World) -> None:
    web.app.state.comparer = comparer(board, Queue())  # type: ignore[attr-defined]

    response = web.post("/trading/paper/strategy/trend/compare", headers={"X-Atlas-Token": board.token})

    assert response.status_code == 200, response.text
    assert "queued as run 1" in response.text
    assert [(a.action, a.status) for a in board.database.recent_actions()] == [("comparison.start", "done")]
    refused = web.post("/trading/paper/strategy/trend/compare", headers={"X-Atlas-Token": board.token})
    assert refused.status_code == 400
    assert "waiting or running" in refused.text


def _solve_first_incident(board: Dashboard, strategy: str) -> None:
    """A solved incident of the one difference that ``live_comparison`` keeps."""
    found = NewFinding(
        key=f"backtest|2026-03-10|{strategy}|AAPL|fill-another price",
        check="backtest",
        strategy=strategy,
        symbol="AAPL",
        serious=False,
        expected="The same.",
        happened="Another price.",
        why="no cause found",
        action="Look.",
        evidence=[],
    )
    board.database.add_incidents("paper", [("2026-03-10", found)])
    [item] = board.database.incidents("paper")
    assert board.database.solve_incident(item.id)


def test_a_solved_difference_is_no_longer_open_in_the_paper_step(
    web: TestClient, board: Dashboard, account: Account
) -> None:
    backtest_behind_the_release(account.releases_db)
    board.database.save_comparison(
        account="paper",
        strategy="trend",
        release_id="trend-1",
        first_day="2026-03-02",
        last_day="2026-03-20",
        bars_day="2026-03-20",
        run_id="replay",
        counts={
            "days": 15,
            "trades": 2,
            "differences": 1,
            "same": 0,
            "compared": 1,
            "following": 0,
            "explained": 0,
            "trades_different": 0,
            "trades_left_out": 0,
            "universe": False,
        },
        differences=[
            {
                "day": "2026-03-10",
                "symbol": "AAPL",
                "kind": "fill",
                "title": "another price",
                "text": ".",
                "explained": False,
                "follows": None,
            }
        ],
    )
    before = comparison_card(board, account, "trend")
    listed = open_differences(board, account)
    _solve_first_incident(board, "trend")
    after = comparison_card(board, account, "trend")

    assert ("Open differences", "1") in before.paper
    assert before.step_note is not None
    assert "mark it as solved" in before.step_note
    assert ("Open differences", "0") in after.paper
    assert after.step_note is None
    assert ("Differences without a known reason", "1") in before.facts
    assert ("Differences without a known reason", "1 (1 marked as solved)") in after.facts
    assert listed == ["trend: 1 difference from its backtest"]
    assert open_differences(board, account) == []


@pytest.mark.parametrize(
    ("entry", "trades", "differences", "count", "words"),
    [
        ("{weight: 0.1}", 3, 0, "3 of 10", "Not confirmed. It trades 2.50% of its 10.00% weight."),
        ("{weight: 0.1}", 12, 1, "12 of 10", "Not confirmed. It trades 2.50% of its 10.00% weight."),
        ("{weight: 0.1}", 10, 0, "10 of 10", "You can confirm it on the trading page."),
        ("{weight: 0.1, full_weight_release: real-1}", 4, 0, "4 of 10", "Confirmed. It trades its full weight."),
        (None, 0, 0, "0 of 10", "Not confirmed. It is not in the portfolio."),
    ],
)
def test_the_card_of_a_live_strategy_shows_the_start_size(
    workspace: Path, entry: str | None, trades: int, differences: int, count: str, words: str
) -> None:
    write_live(workspace, entry)
    web = TestClient(create_app(load_settings(workspace / "config" / "dashboard.yaml")), base_url=BASE_URL)
    board: Dashboard = web.app.state.dashboard  # type: ignore[attr-defined]
    live_comparison(board.database, trades, differences)

    card = comparison_card(board, board.trading["live"].account, "real")

    figures = dict(card.paper)
    assert card.step_title == "Size at the start"
    assert figures["Matching live trades"] == count
    assert figures["Open differences"] == str(differences)
    assert words in figures["Full weight"]
    assert (card.step_note is not None) == bool(differences)

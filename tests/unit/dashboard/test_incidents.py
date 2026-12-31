"""The incident reports in the dashboard: what is read, what is kept, the thread, the pages and the text (R52-R54)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from src.core.paper_evidence import compared
from src.core.releases import ReleaseStore
from src.dashboard.actions import ActionRefused
from src.dashboard.app import create_app
from src.dashboard.incident_view import incident_list, open_words, report_text
from src.dashboard.incidents import IncidentKeeper, scrub
from src.dashboard.log_lines import read_log_records
from src.dashboard.own_db import NewFinding, OwnDatabase
from src.dashboard.settings import load_settings
from src.dashboard.trading_process import ProcessView
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.signal_helpers import Records, log_record, write_log
from tests.unit.dashboard.step_helpers import text_of
from tests.unit.dashboard.trading_helpers import live_state, sql, write_accounts


if TYPE_CHECKING:
    from pathlib import Path

    from src.core.live_api import LiveState
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


LONDON = ZoneInfo("Europe/London")
DAY = "2026-03-18"
"""A Wednesday."""
EVENING = datetime(2026, 3, 18, 22, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = EVENING

    def __call__(self) -> datetime:
        return self.now


class Notifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def notify(self, severity: str, event: str, message: str, *_more: object) -> None:
        self.sent.append((severity, event, message))


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path, releases=("trend",))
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
    return board.trading["paper"].account


@pytest.fixture
def records(account: Account) -> Records:
    result = Records(account)
    sql(
        account.audit_db,
        "INSERT INTO strategy_transitions (strategy_name, from_state, to_state, reason, timestamp) "
        "VALUES ('trend', 'promoted', 'active', NULL, '2026-03-18T09:00:00+00:00')",
    )
    write_log(account.log_file, log_record(datetime(2026, 3, 18, 9, tzinfo=UTC), "Starting live system (mode=paper)"))
    return result


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def keeper(board: Dashboard, clock: Clock) -> IncidentKeeper:
    return IncidentKeeper(board.trading, board.database, time_zone=LONDON, now=clock)


def stopped(account: Account) -> None:
    write_log(
        account.log_file,
        log_record(datetime(2026, 3, 18, 9, tzinfo=UTC), "Starting live system (mode=paper)"),
        log_record(datetime(2026, 3, 18, 21, tzinfo=UTC), "Live system stopped"),
    )


def checks_of(board: Dashboard, day: str = DAY) -> list[tuple[str, str]]:
    return [(item.check, item.status) for item in board.database.incidents("paper", day=day)]


def finding(key: str = "k", **values: Any) -> NewFinding:
    fields: dict[str, Any] = {
        "check": "books",
        "strategy": "trend",
        "symbol": "AAPL",
        "serious": True,
        "expected": "The same.",
        "happened": "It differs.",
        "why": "no cause found",
        "action": "Look in TWS.",
        "evidence": [],
    }
    return NewFinding(key=key, **{**fields, **values})


def save(database: OwnDatabase, *found: NewFinding, judged: tuple[str, ...] = ("books",)) -> None:
    database.save_report("paper", DAY, list(found), judged=judged, notes=[], complete=True)


# ── Keeping ──────────────────────────────────────────────────────────────


def test_a_finding_seen_again_is_updated_and_keeps_its_note(tmp_path: Path) -> None:
    database = OwnDatabase(tmp_path / "own.sqlite")
    save(database, finding())
    [first] = database.incidents("paper")
    database.set_incident_note(first.id, "I sold by hand.")
    save(database, finding(happened="It differs more."))
    [again] = database.incidents("paper")
    assert (again.id, again.happened, again.note) == (first.id, "It differs more.", "I sold by hand.")


def test_one_that_is_gone_is_closed_and_opens_again_but_a_solved_one_stays(tmp_path: Path) -> None:
    database = OwnDatabase(tmp_path / "own.sqlite")
    save(database, finding("a"), finding("b"))
    first = next(item for item in database.incidents("paper") if item.key == "a")
    assert database.solve_incident(first.id)
    assert not database.solve_incident(first.id)
    save(database)
    found = {item.key: item for item in database.incidents("paper")}
    assert (found["a"].status, found["b"].status) == ("solved", "closed")
    assert found["b"].closed_reason
    save(database, finding("a"), finding("b"))
    found = {item.key: item for item in database.incidents("paper")}
    assert (found["a"].status, found["b"].status, found["b"].closed_reason) == ("solved", "open", None)


def test_a_check_that_had_no_basis_closes_nothing(tmp_path: Path) -> None:
    database = OwnDatabase(tmp_path / "own.sqlite")
    save(database, finding())
    save(database, judged=("run",))
    assert [item.status for item in database.incidents("paper")] == ["open"]


def test_a_database_of_version_2_gets_the_two_tables(tmp_path: Path) -> None:
    path = tmp_path / "own.sqlite"
    OwnDatabase(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE reports")
        connection.execute("DROP TABLE incidents")
        connection.execute("UPDATE schema_version SET version = 2")
    database = OwnDatabase(path)
    save(database, finding())
    assert len(database.incidents("paper")) == 1


# ── Making reports ───────────────────────────────────────────────────────


def test_a_day_on_which_the_run_is_recorded_has_no_findings(
    board: Dashboard, account: Account, records: Records, keeper: IncidentKeeper
) -> None:
    records.signal("no_signal", signal=None, at=datetime(2026, 3, 18, 13, 5, tzinfo=UTC))
    stopped(account)
    assert keeper.make("paper") == "The reports of 1 day are made."
    assert checks_of(board) == []
    [line] = incident_list(board.database, account).days
    assert (line.result, line.open) == ("No findings", 0)
    assert open_words(board.database, "paper") is None


def test_a_missed_run_is_found_with_its_reason_and_closes_by_itself(
    board: Dashboard, account: Account, records: Records, keeper: IncidentKeeper
) -> None:
    write_log(
        account.log_file,
        log_record(datetime(2026, 3, 18, 9, tzinfo=UTC), "Starting live system (mode=paper)"),
        log_record(datetime(2026, 3, 18, 10, tzinfo=UTC), "Live system stopped"),
    )
    keeper.make("paper")
    [found] = board.database.incidents("paper")
    assert (found.check, found.strategy) == ("run", "trend")
    assert "stopped on purpose" in found.why
    assert open_words(board.database, "paper") == "1 open incident"
    records.signal("no_signal", signal=None, at=datetime(2026, 3, 18, 13, 5, tzinfo=UTC))
    keeper.make("paper")
    assert checks_of(board) == [("run", "closed")]


def test_a_run_of_an_earlier_day_that_ended_later_is_no_crash(
    board: Dashboard, account: Account, records: Records, keeper: IncidentKeeper, clock: Clock
) -> None:
    records.signal("no_signal", signal=None, at=datetime(2026, 3, 18, 13, 5, tzinfo=UTC))
    write_log(
        account.log_file,
        log_record(datetime(2026, 3, 18, 9, tzinfo=UTC), "Starting live system (mode=paper)"),
        log_record(datetime(2026, 3, 19, 15, tzinfo=UTC), "Live system stopped"),
    )
    clock.now = datetime(2026, 3, 19, 22, tzinfo=UTC)
    records.signal("no_signal", signal=None, at=datetime(2026, 3, 19, 13, 5, tzinfo=UTC))
    keeper.make("paper")
    assert checks_of(board) == []
    assert checks_of(board, "2026-03-19") == []


def test_without_the_calendar_no_run_is_judged(
    board: Dashboard, records: Records, keeper: IncidentKeeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.dashboard import incidents as module
    from src.dashboard.price_data import PriceDataError

    def broken(*_args: object, **_kwargs: object) -> list[object]:
        msg = "no calendar"
        raise PriceDataError(msg)

    monkeypatch.setattr(module, "sessions", broken)
    keeper.make("paper")
    assert [check for check, _ in checks_of(board) if check == "run"] == []
    report = board.database.report("paper", DAY)
    assert report is not None
    assert any("cannot tell whether the market was open" in note for note in report.notes)


def test_a_database_that_cannot_be_read_is_a_finding(
    board: Dashboard, account: Account, records: Records, keeper: IncidentKeeper
) -> None:
    account.state_db.write_bytes(b"not a database")
    keeper.make("paper")
    found = [item for item in board.database.incidents("paper") if item.check == "records"]
    assert found
    assert all("cannot be read" in item.happened for item in found)


def test_a_serious_finding_and_the_lines_around_it_hold_no_account_number(
    board: Dashboard, account: Account, records: Records, keeper: IncidentKeeper
) -> None:
    records.signal("no_signal", signal=None, at=datetime(2026, 3, 18, 13, 5, tzinfo=UTC))
    sql(
        account.state_db,
        "INSERT INTO risk_events (timestamp, strategy_name, symbol, event_type, reason, severity) "
        "VALUES ('2026-03-18T15:00:00+00:00', 'trend', 'AAPL', 'position_difference', "
        "'Account DU1234567 differs <b>here</b>', 'critical')",
    )
    write_log(
        account.log_file,
        log_record(datetime(2026, 3, 18, 9, tzinfo=UTC), "Starting live system (mode=paper)"),
        log_record(datetime(2026, 3, 18, 15, tzinfo=UTC), "AAPL of DU1234567, token=abc123", "WARNING"),
    )
    keeper.make("paper")
    [found] = [item for item in board.database.incidents("paper") if item.check == "books"]
    assert found.serious
    report = board.database.report("paper", DAY)
    assert report is not None
    text = report_text(account, report, board.database.incidents("paper", day=DAY), "abc")
    assert "DU1234567" not in text + found.happened + "".join(found.evidence)
    assert "abc123" not in text
    assert "trend: release trend-1, AAPL" in text
    assert str(account.log_file.parent.parent) not in text


def test_scrub_leaves_out_secrets_and_addresses_of_telegram() -> None:
    text = scrub("https://api.telegram.org/bot123456:ABC/sendMessage password: hunter2 U7654321")
    assert not any(part in text for part in ("api.telegram.org", "hunter2", "U7654321"))


def test_a_dry_run_gets_no_report(keeper: IncidentKeeper) -> None:
    with pytest.raises(ActionRefused, match="dry run"):
        keeper.make("dry_run")


def answering(monkeypatch: pytest.MonkeyPatch, board: Dashboard, busy_until: datetime | None) -> None:
    state: LiveState = live_state(busy_until=busy_until)
    view = ProcessView(running=True, state="running", live=state)
    monkeypatch.setattr(board.trading["paper"], "look", lambda **_kwargs: view)


def test_nothing_is_made_around_a_morning_run(
    board: Dashboard, records: Records, keeper: IncidentKeeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    answering(monkeypatch, board, EVENING + timedelta(minutes=10))
    keeper.tick()
    assert board.database.reports("paper") == []
    with pytest.raises(ActionRefused, match="Try again after 22:10"):
        keeper.make("paper")


def test_a_look_is_made_again_only_when_something_happened(
    board: Dashboard, records: Records, keeper: IncidentKeeper, clock: Clock
) -> None:
    keeper.tick()
    [first] = board.database.reports("paper")
    sql(board.database.path, "UPDATE reports SET at = 'before'")
    clock.now += timedelta(minutes=1)
    keeper.tick()
    assert board.database.reports("paper")[0].at == "before"
    clock.now = datetime(2026, 3, 19, 22, tzinfo=UTC)
    keeper.tick()
    assert [report.day for report in board.database.reports("paper")][:1] == ["2026-03-19"]
    assert first.day == DAY


def test_one_alert_for_a_serious_finding_of_the_comparison_also_over_a_restart(
    board: Dashboard, records: Records, clock: Clock
) -> None:
    records.signal("no_signal", signal=None, at=datetime(2026, 3, 18, 13, 5, tzinfo=UTC))
    difference = {"day": DAY, "kind": "signal", "title": "another signal", "symbol": "AAPL", "text": "It sold."}
    price = {**difference, "kind": "price", "title": "another price"}
    board.database.save_comparison(
        account="paper",
        strategy="trend",
        release_id="trend-1",
        first_day=DAY,
        last_day=DAY,
        bars_day=DAY,
        run_id="0123456789ab",
        counts={},
        differences=[difference, price],
    )
    notifier = Notifier()
    for _ in range(2):
        keeper = IncidentKeeper(board.trading, board.database, time_zone=LONDON, now=clock)
        keeper.start(None)
        keeper.close()
        keeper._notifier = notifier  # the looks of the test run without the thread
        keeper.tick()
    assert [(severity, event) for severity, event, _ in notifier.sent] == [("CRITICAL", "incident")]
    assert "trend AAPL, 18 March 2026" in notifier.sent[0][2]
    assert len([item for item in board.database.incidents("paper") if item.check == "backtest"]) == 2


def test_the_thread_starts_and_stops(keeper: IncidentKeeper) -> None:
    keeper.start(None)
    keeper.close()
    keeper.close()


# ── The log ──────────────────────────────────────────────────────────────


def test_only_the_wanted_lines_of_the_part_are_read_and_a_cut_is_said(tmp_path: Path) -> None:
    log = tmp_path / "live_paper.jsonl"
    at = datetime(2026, 3, 18, 12, tzinfo=UTC)
    write_log(
        log,
        log_record(at - timedelta(hours=1), "too early", "ERROR"),
        log_record(at, "Starting live system (mode=paper)"),
        log_record(at, "nothing of interest"),
        log_record(at, "first warning of DU1234567", "WARNING"),
        log_record(at, "second warning", "WARNING"),
    )

    def read(**values: Any) -> Any:
        return read_log_records(log, at, at + timedelta(minutes=1), levels=frozenset({"WARNING"}), **values)

    whole = read(starting=("Starting live system",))
    assert [message.split()[0] for _, _, message in whole.lines] == ["Starting", "first", "second"]
    assert "DU1234567" not in whole.lines[1][2]
    assert (whole.cut, whole.problem) == (False, None)
    assert (len(read(most=1).lines), read(most=1).cut) == (1, True)
    ticks = iter(range(0, 1000, 10))
    assert read(clock=lambda: next(ticks)).cut
    assert read_log_records(tmp_path / "none.jsonl", at, at).problem == "There is no log file."


def test_a_log_that_is_cut_gives_no_finding_about_crashes(
    board: Dashboard,
    records: Records,
    keeper: IncidentKeeper,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dashboard import incidents as module

    def cut(*args: Any, **values: Any) -> Any:
        found = read_log_records(*args, **values)
        return type(found)(found.lines, cut=True)

    monkeypatch.setattr(module, "read_log_records", cut)
    keeper.make("paper")
    assert [check for check, _ in checks_of(board) if check in {"process", "log"}] == []
    report = board.database.report("paper", DAY)
    assert report is not None
    assert any("too large to read whole" in note for note in report.notes)


# ── The pages ────────────────────────────────────────────────────────────


def post(web: TestClient, board: Dashboard, path: str, **data: str) -> Any:
    return web.post(path, data=data, headers={"X-Atlas-Token": board.token, "HX-Request": "true"})


def test_the_pages_the_note_solved_and_the_text_file(web: TestClient, board: Dashboard, account: Account) -> None:
    assert "No report has been made yet." in text_of(web.get("/trading/paper/incidents").text)
    save(board.database, finding(happened="<script>alert(1)</script> differs.", evidence=["<b>line</b>"]))
    [item] = board.database.incidents("paper")
    listing = web.get("/trading/paper/incidents").text
    assert "<script>alert(1)" not in listing
    assert "1 finding, 1 open" in text_of(listing)
    page = web.get(f"/trading/paper/incidents/{DAY}").text
    assert "<b>line</b>" not in page
    assert "&lt;b&gt;line&lt;/b&gt;" in page
    assert "1 open incident, 1 serious" in text_of(web.get("/parts/overview").text)

    assert post(web, board, f"/incidents/{item.id}/note", note="Sold by hand.").status_code == 204
    assert post(web, board, f"/incidents/{item.id}/note", note="x" * 2001).status_code == 400
    assert post(web, board, f"/incidents/{item.id}/solve").status_code == 204
    assert post(web, board, f"/incidents/{item.id}/solve").status_code == 400
    assert post(web, board, "/incidents/999/solve").status_code == 400

    answer = web.get(f"/trading/paper/incidents/{DAY}/text")
    assert answer.headers["content-disposition"] == f'attachment; filename="atlas-incidents-paper-{DAY}.md"'
    assert "Note of the operator: Sold by hand." in answer.text
    assert "State: Solved" in answer.text


def test_a_day_without_findings_gives_one_line(web: TestClient, board: Dashboard) -> None:
    save(board.database)
    assert "No findings" in text_of(web.get(f"/trading/paper/incidents/{DAY}").text)
    assert "18 Mar 2026 No findings" in text_of(web.get("/trading/paper/incidents").text)


def test_a_dry_run_says_why_it_has_no_reports_and_unknown_pages_are_not_found(web: TestClient) -> None:
    assert web.get("/trading/paper/incidents/not-a-day").status_code == 404
    assert web.get("/trading/paper/incidents/2026-01-01").status_code == 404
    assert web.get("/trading/nothing/incidents").status_code == 404


def test_incidents_that_cannot_be_read_are_said(
    web: TestClient, board: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> list[object]:
        msg = "disk image is malformed"
        raise sqlite3.DatabaseError(msg)

    monkeypatch.setattr(board.database, "incidents", broken)
    assert "cannot be read" in text_of(web.get("/trading/paper/incidents").text)
    assert open_words(board.database, "paper") == "The incidents cannot be read."


# ── Differences of days that are not looked at any more ──────────────────


def _late_difference(board: Dashboard, **values: Any) -> None:
    """A comparison up to today that found something on a day of long ago."""
    difference = {
        "day": "2026-03-02",
        "kind": "signal",
        "title": "another signal",
        "symbol": "AAPL",
        "text": "It sold.",
        "explained": False,
        "follows": None,
    }
    board.database.save_comparison(
        account="paper",
        strategy="trend",
        release_id="trend-1",
        first_day="2026-03-02",
        last_day=DAY,
        bars_day=DAY,
        run_id="0123456789ab",
        counts={"days": 13, "trades": 1},
        differences=[
            difference | values,
            difference | {"day": "2026-03-03", "explained": True},
            difference | {"day": "2026-03-04", "follows": "2026-03-02"},
        ],
    )


def test_an_old_difference_gets_one_incident_that_keeps_its_state(
    web: TestClient, board: Dashboard, account: Account, records: Records, keeper: IncidentKeeper
) -> None:
    records.signal("no_signal", signal=None, at=datetime(2026, 2, 27, 14, 5, tzinfo=UTC))
    board.database.save_report("paper", "2026-03-02", [], judged=[], notes=["An old note."], complete=True)
    _late_difference(board)

    keeper.make("paper")

    [item] = [found for found in board.database.incidents("paper") if found.check == "backtest"]
    assert (item.day, item.status, item.strategy) == ("2026-03-02", "open", "trend")
    old = board.database.report("paper", "2026-03-02")
    assert old is not None
    assert old.notes == ["An old note."]
    release = ReleaseStore.for_mode(account.releases_db, "paper").get("trend")
    assert compared(board.database.path, "paper", release).open_differences == 1

    assert board.database.solve_incident(item.id)
    keeper.make("paper")

    [again] = [found for found in board.database.incidents("paper") if found.check == "backtest"]
    assert (again.id, again.status) == (item.id, "solved")
    assert compared(board.database.path, "paper", release).open_differences == 0


def test_an_old_difference_is_visible_without_a_report_of_its_day_and_told_once(
    web: TestClient, board: Dashboard, records: Records, keeper: IncidentKeeper
) -> None:
    records.signal("no_signal", signal=None, at=datetime(2026, 2, 27, 14, 5, tzinfo=UTC))
    _late_difference(board)
    notifier = Notifier()
    keeper._notifier = notifier  # the looks of the test run without the thread

    keeper.tick()
    keeper.tick()

    assert board.database.report("paper", "2026-03-02") is None
    assert len([message for _, _, message in notifier.sent if "2 March 2026" in message]) == 1
    listing = text_of(web.get("/trading/paper/incidents").text)
    assert "2 Mar 2026 1 finding, 1 open" in listing
    page = web.get("/trading/paper/incidents/2026-03-02")
    assert page.status_code == 200
    assert "Atlas made no report of this day." in page.text
    assert "Another signal. It sold." in page.text
    assert web.get("/trading/paper/incidents/2026-03-02/text").status_code == 200

"""The page that compares runs, and the pages and actions of the reference runs, on real saved runs."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import pytest
import time_machine

from src.backtest.references import check_references
from src.core.backtest_references import ReferenceStore
from src.core.backtest_results import BacktestStore
from src.dashboard.jobs import REFERENCE_CHECK
from src.dashboard.settings import load_settings
from tests.unit.backtest.test_strategy_runs import TODAY, buyer
from tests.unit.dashboard.test_backtest_routes import make_folder, post, queued, run, text_of


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from fastapi.testclient import TestClient

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings
    from tests.unit.backtest.test_strategy_runs import Folder


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=False):
        yield


@pytest.fixture
def folder(workspace: Path) -> Folder:
    """The folder of the tests of the result pages."""
    return make_folder(workspace)


@pytest.fixture
def settings(folder: Folder) -> Settings:
    return load_settings(folder.root / "config" / "dashboard.yaml")


def checked(folder: Folder) -> None:
    check_references(folder.settings(), [], on_event=lambda _event: None, stop_requested=lambda: False)


def compare_address(*run_ids: str, page: str = "/backtests/compare") -> str:
    return page + "?" + "&".join(f"run={run_id}" for run_id in run_ids)


# ── Comparing ────────────────────────────────────────────────────────────


def test_the_list_has_boxes_for_finished_runs_and_marks_references(client: TestClient, folder: Folder) -> None:
    finished = run(folder, buyer())
    stopped, _ = folder.run(buyer(), stop=lambda: True)
    ReferenceStore(folder.database).add(finished)

    page = client.get("/backtests").text

    assert f'name="run" value="{finished}"' in page
    assert f'value="{stopped}"' not in page
    assert 'action="/backtests/compare"' in page
    assert 'badge-neutral">Reference<' in page
    assert 'href="/backtests/references"' in page


def test_two_runs_are_compared(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    one = run(folder, buyer(weight=0.5), label="half")
    two = run(folder, buyer(weight=0.25), label="quarter")
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE backtest_trades SET exit_price = exit_price + 1 WHERE run_id = ?", (two,))

    page = client.get(compare_address(one, two))

    assert page.status_code == 200
    text = text_of(page)
    assert "Strategy buyer: weight (% of the money) 50 25" in text
    assert "A. half" in page.text
    assert "B. quarter" in page.text
    assert "In both, but different" in page.text
    stored = BacktestStore(folder.database).run(one)
    assert stored is not None
    dashboard.database.set_setting("currency", "USD")
    assert f"USD\u00a0{stored.metrics['USD']['end_equity']:,.2f}" in client.get(compare_address(one, two)).text

    curves = client.get(compare_address(one, two, page="/backtests/compare/curves")).json()
    assert (curves["portfolio"], curves["equal"], curves["currency"]) == (None, True, "USD")
    assert [line["name"] for line in curves["strategies"]] == ["A. half", "B. quarter"]
    assert len(curves["strategies"][0]["return"]) == len(curves["days"])


def test_four_runs_are_compared_without_their_trades(client: TestClient, folder: Folder) -> None:
    runs = [run(folder, buyer(), end=f"2026-03-0{day}") for day in (2, 3, 4, 5)]

    page = client.get(compare_address(*runs))

    assert "D. buyer" in page.text
    assert "The trades are compared for two runs." in page.text
    curves = client.get(compare_address(*runs, page="/backtests/compare/curves")).json()
    # A shorter run has no value on the days after its end.
    assert curves["strategies"][0]["return"][-1] is None
    assert curves["strategies"][3]["return"][-1] is not None


def test_runs_over_different_days_say_what_was_compared(client: TestClient, folder: Folder) -> None:
    one = run(folder, buyer())
    two = run(folder, buyer(), start="2026-02-16")

    page = text_of(client.get(compare_address(one, two)))

    assert "cover different days" in page
    assert "Over 17 Feb 2026 to 13 Mar 2026" in page  # the 16th was a holiday


@pytest.mark.parametrize("number", [0, 1, 5])
def test_another_number_of_runs_is_said(client: TestClient, folder: Folder, number: int) -> None:
    runs = [run(folder, buyer()) for _ in range(number)]

    page = client.get(compare_address(*runs))

    assert page.status_code == 200
    assert "two, three or four" in page.text
    assert "results.js" not in page.text
    assert client.get(compare_address(*runs, page="/backtests/compare/curves")).status_code == 404


def test_unknown_and_unfinished_runs_are_not_compared(client: TestClient, folder: Folder) -> None:
    one = run(folder, buyer())
    stopped, _ = folder.run(buyer(), stop=lambda: True, label="given up")

    assert client.get(compare_address(one, "0123456789ab")).status_code == 404
    assert "Not finished: given up" in client.get(compare_address(one, stopped)).text
    assert "You chose 1" in client.get(compare_address(one, one)).text


# ── Reference runs ───────────────────────────────────────────────────────


def test_a_run_is_marked_and_unmarked_from_its_page(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    run_id = run(folder, buyer())
    assert "Keep as a reference" in client.get(f"/backtests/{run_id}").text

    response = post(client, dashboard, f"/backtests/{run_id}/reference", {"note": "<b>good</b>"})

    assert (response.status_code, response.headers["HX-Refresh"]) == (204, "true")
    page = client.get(f"/backtests/{run_id}").text
    assert "No longer a reference" in page
    assert "Note: &lt;b&gt;good&lt;/b&gt;" in page
    assert dashboard.database.recent_actions()[0].action == "references.add"

    assert post(client, dashboard, f"/backtests/{run_id}/reference/remove", {}).status_code == 204
    assert ReferenceStore(folder.database).all() == []
    assert dashboard.database.recent_actions()[0].action == "references.remove"
    again = post(client, dashboard, f"/backtests/{run_id}/reference/remove", {})
    assert (again.status_code, "not a reference run" in again.text) == (400, True)


def test_marking_refuses_what_cannot_be_a_reference(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    stopped, _ = folder.run(buyer(), stop=lambda: True)
    response = post(client, dashboard, f"/backtests/{stopped}/reference", {})
    assert response.status_code == 400
    assert "is not finished" in response.text
    assert post(client, dashboard, "/backtests/0123456789ab/reference", {}).status_code == 404
    assert client.post(f"/backtests/{stopped}/reference").status_code == 403
    replay = run(folder, buyer())
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE backtest_runs SET release_id = 'r1' WHERE run_id = ?", (replay,))
    assert "Keep as a reference" not in client.get(f"/backtests/{replay}").text
    assert post(client, dashboard, f"/backtests/{replay}/reference", {}).status_code == 400


def test_the_page_of_reference_runs_shows_the_last_check(client: TestClient, folder: Folder) -> None:
    assert "There is no reference run" in client.get("/backtests/references").text
    assert 'id="check-all"' not in client.get("/backtests/references").text
    good = run(folder, buyer(symbol="BBB"), label="good one")
    bad = run(folder, buyer(), label="bad one")
    store = ReferenceStore(folder.database)
    store.add(good)
    store.add(bad)
    page = client.get("/backtests/references").text
    assert page.count("Not checked yet") == 2
    assert 'id="check-all"' in page

    bars = folder.store.read("AAA", "STK", "1 day")
    assert bars is not None
    bars["open"] += 0.25
    shutil.rmtree(folder.root / "historical" / "STK" / "AAA")
    folder.store.write(bars, "AAA", "STK", "1 day")
    checked(folder)

    page = client.get("/backtests/references")
    text = text_of(page)
    assert 'outcome-same">Same<' in page.text
    assert 'outcome-differs">Differs<' in page.text
    assert "The stored prices of AAA have changed since the run." in text
    assert "In both, but different" in page.text
    assert "Final equity GBP" in text

    shutil.rmtree(folder.root / "historical" / "STK" / "AAA")
    checked(folder)
    assert "Could not be repeated" in client.get("/backtests/references").text
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("DELETE FROM backtest_runs WHERE run_id = ?", (good,))
    assert "The saved run is not there any more." in client.get("/backtests/references").text


def test_check_all_queues_the_command_after_a_confirmation(
    client: TestClient, dashboard: Dashboard, folder: Folder
) -> None:
    ReferenceStore(folder.database).add(run(folder, buyer()))
    dialog = client.get("/backtests/references/confirm-check")
    assert "Atlas repeats the reference run" in dialog.text
    assert "/backtests/references/check" in dialog.text
    refused = post(client, dashboard, "/backtests/references/check", {})
    assert (refused.status_code, queued(client)) == (400, [])

    response = post(client, dashboard, "/backtests/references/check", {"confirmed": "yes"})

    assert response.status_code == 204, response.text
    [job] = queued(client)
    assert response.headers["HX-Redirect"] == f"/runs/{job.id}"
    assert job.kind == REFERENCE_CHECK.name
    assert job.arguments[1:] == ("reference", "check")
    assert client.app.state.jobs.kinds[job.kind].describe(job.arguments).startswith("Repeat every")  # type: ignore[attr-defined]
    assert json.dumps(job.arguments[0]).startswith('"--config=')
    assert dashboard.database.recent_actions()[0].action == "references.check"


def test_nothing_is_queued_without_reference_runs(client: TestClient, dashboard: Dashboard, folder: Folder) -> None:
    response = post(client, dashboard, "/backtests/references/check", {"confirmed": "yes"})
    assert (response.status_code, queued(client)) == (400, [])


def test_a_damaged_database_is_said(client: TestClient, folder: Folder) -> None:
    folder.database.parent.mkdir(exist_ok=True)
    folder.database.write_bytes(b"not a database" * 100)
    page = client.get("/backtests/references")
    assert page.status_code == 200
    assert "cannot be read" in page.text


# ── The table of signals on the result page ──────────────────────────────


def test_signals_without_a_signal_are_left_out_unless_all_are_asked_for(client: TestClient, folder: Folder) -> None:
    run_id = run(folder, buyer())
    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute(
            "UPDATE backtest_signals SET outcome = 'no_signal', reason = 'nothing to do' WHERE run_id = ? "
            "AND number <= 3",
            (run_id,),
        )
    store = BacktestStore(folder.database)
    total = store.signals(run_id, "", 1, 1)[1]
    part = f"/parts/backtests/{run_id}/signals"

    shown = client.get(part).text
    assert f"{total - 3} signals" in shown
    assert "Nothing to do" not in shown
    everything = client.get(f"{part}?outcome=all").text
    assert f"{total} signals" in everything
    assert "Nothing to do" in everything
    assert "3 signals" in client.get(f"{part}?outcome=no_signal").text

    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("UPDATE backtest_signals SET outcome = 'no_signal' WHERE run_id = ?", (run_id,))
    assert "There are only days without a signal." in client.get(part).text

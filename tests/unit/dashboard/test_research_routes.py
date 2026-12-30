"""The Runs pages."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from src.dashboard.jobs import JobStatus
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.job_helpers import FAKE, KINDS, add, end_processes, job, until, until_ended, until_said


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from fastapi import FastAPI

    from src.dashboard.jobs import JobQueue
    from src.dashboard.rendering import Dashboard


@pytest.fixture
def queue(app: FastAPI) -> Iterator[JobQueue]:
    jobs: JobQueue = app.state.jobs
    jobs._script, jobs.kinds, jobs._kill_after = FAKE, KINDS, jobs._kill_after * 0
    yield jobs
    end_processes(jobs)


@pytest.fixture
def token(dashboard: Dashboard) -> dict[str, str]:
    return {"X-Atlas-Token": dashboard.token, "HX-Request": "true"}


def test_the_empty_page(client: TestClient) -> None:
    text = client.get("/runs").text

    assert "Nothing is running." in text
    assert "Nothing is waiting." in text
    assert "No run has ended yet." in text
    assert 'hx-trigger="every 5s' in text
    assert '<a href="/runs" aria-current="page">Runs</a>' in text


def test_running_waiting_and_ended(client: TestClient, queue: JobQueue, tmp_path: Path) -> None:
    ended = add(queue, "exit", "1", title="Broke")
    until_ended(queue, ended)
    running = add(queue, "events", str(tmp_path / "go"), title="Runs now")
    first = add(queue, "result", title="Next")
    second = add(queue, "result", title="Later")
    until(queue, lambda: job(queue, running).share == 0.5)

    text = client.get("/runs").text

    assert 'hx-trigger="every 2s' in text
    assert 'value="50"' in text
    assert "2026-02-02: 50%" in text
    assert f'id="stop-{running}"' in text
    assert text.index("Next</a>") < text.index("Later</a>")
    assert f'id="front-{first}"' not in text
    assert f'id="front-{second}"' in text
    assert '<span class="run-failed">Failed</span>' in text


def test_filters_and_pages_are_applied_on_the_server(client: TestClient, queue: JobQueue) -> None:
    for number in range(27):
        queue.stop(add(queue, "result", title=f"Work {number}!"))

    first = client.get("/runs").text
    second = client.get("/runs?page=2").text
    failed = client.get("/parts/runs/ended?status=failed").text
    other = client.get("/runs?kind=update_prices").text

    assert "27 runs, page 1 of 2" in first
    assert "Work 26!" in first
    assert "Work 1!" not in first
    assert "Work 1!" in second
    assert "No run matches these filters." in failed
    assert "No run matches these filters." in other
    assert 'hx-get="/parts/runs/ended?status=failed&amp;page=1"' in failed
    assert client.get("/runs?page=x&status=nonsense&kind=nonsense").status_code == 200


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/runs/99", 404),
        ("/runs/0", 404),
        (f"/runs/{2**70}", 404),
        ("/runs/99/output", 404),
        ("/parts/runs/99", 404),
        ("/runs/99/confirm-end", 404),
        ("/runs/..%2F..%2Fsecret/output", 404),
        ("/runs/abc", 400),
    ],
)
def test_an_id_that_is_not_ours(client: TestClient, queue: JobQueue, path: str, status: int) -> None:
    assert client.get(path).status_code == status


@pytest.mark.parametrize("action", ["stop", "front", "end"])
def test_a_change_to_a_run_that_is_not_there_is_refused(
    client: TestClient, queue: JobQueue, token: dict[str, str], action: str
) -> None:
    response = client.post(f"/runs/99/{action}", headers=token, data={"confirmed": "yes"})

    assert response.status_code == 400


def test_the_detail_page_escapes_what_the_process_wrote(client: TestClient, queue: JobQueue) -> None:
    number = add(queue, "text", "<script>alert(1)</script>", title="<b>title</b>")
    until_ended(queue, number)

    page = client.get(f"/runs/{number}").text
    raw = client.get(f"/runs/{number}/output")

    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<b>title</b>" not in page
    assert raw.headers["content-type"] == "text/plain; charset=utf-8"
    assert raw.headers["x-content-type-options"] == "nosniff"
    assert raw.text.strip() == "<script>alert(1)</script>"
    assert 'hx-trigger="every' not in page.split('id="run"')[1]


def test_the_detail_page_shows_the_result_and_the_last_lines(client: TestClient, queue: JobQueue) -> None:
    result = add(queue, "result")
    many = add(queue, "cat", "{input}", input_text="\n".join(f"line {n}." for n in range(400)))
    until_ended(queue, many)

    table = client.get(f"/runs/{result}").text
    lines = client.get(f"/parts/runs/{many}").text

    assert "<td>file.name</td>" in table
    assert "<td>a.csv</td>" in table
    assert "research.py result" in table
    assert "line 399." in lines
    assert "line 100." in lines
    assert "line 99." not in lines


def test_a_waiting_run_refreshes_and_has_no_output(client: TestClient, queue: JobQueue) -> None:
    number = add(queue, "result")

    text = client.get(f"/runs/{number}").text

    assert f'hx-get="/parts/runs/{number}" hx-trigger="every 2s' in text
    assert "No output yet." in text
    assert client.get(f"/runs/{number}/output").status_code == 404


def test_update_is_asked_about_first(client: TestClient, queue: JobQueue) -> None:
    text = client.get("/runs/confirm/update-prices?scope=symbols&symbols=ko,+pep").text

    assert "<dialog" in text
    assert "Download new bars up to today for KO, PEP." in text
    assert "needs TWS or IB Gateway" in text
    assert "scheduled trading run" in text
    assert 'name="confirmed" value="yes"' in text
    assert queue.queued() == []


@pytest.mark.parametrize(
    ("scope", "symbols", "expected"),
    [
        ("all", "ignored", ()),
        ("universe", "", ("--universe=all",)),
        ("symbols", "ko, PEP ko", ("--symbols=KO,PEP",)),
    ],
)
def test_update_is_queued_and_recorded(
    client: TestClient,
    queue: JobQueue,
    dashboard: Dashboard,
    token: dict[str, str],
    scope: str,
    symbols: str,
    expected: tuple[str, ...],
) -> None:
    data = {"scope": scope, "symbols": symbols, "confirmed": "yes"}

    response = client.post("/runs/update-prices", headers=token, data=data)

    assert (response.status_code, response.headers["hx-trigger"]) == (204, "runs-changed")
    [queued] = queue.queued()
    config = f"--config={dashboard.settings.research_config_path}"
    assert queued.arguments == (config, "update", *expected)
    action = dashboard.database.recent_actions()[0]
    assert (action.action, action.status, action.result) == ("jobs.start", "done", f"Queued as run {queued.id}.")
    assert queued.action_id == action.id


@pytest.mark.parametrize(
    "data",
    [
        {"scope": "all"},
        {"scope": "everything", "confirmed": "yes"},
        {"scope": "symbols", "symbols": "", "confirmed": "yes"},
        {"scope": "symbols", "symbols": "--universe=all", "confirmed": "yes"},
        {"scope": "symbols", "symbols": "KO;rm", "confirmed": "yes"},
    ],
)
def test_update_that_is_refused(
    client: TestClient, queue: JobQueue, dashboard: Dashboard, token: dict[str, str], data: dict[str, str]
) -> None:
    response = client.post("/runs/update-prices", headers=token, data=data)

    assert response.status_code == 400
    assert queue.queued() == []
    assert dashboard.database.recent_actions()[0].status == "refused"


def test_a_change_needs_the_token(client: TestClient, queue: JobQueue) -> None:
    number = add(queue, "result")

    assert client.post(f"/runs/{number}/stop").status_code == 403
    assert job(queue, number).status is JobStatus.QUEUED


def test_to_the_front_stop_and_end_now(
    client: TestClient, queue: JobQueue, dashboard: Dashboard, token: dict[str, str]
) -> None:
    running = add(queue, "ignore")
    first = add(queue, "result")
    second = add(queue, "result")
    until_said(queue, running, "ignoring")

    assert client.post(f"/runs/{second}/front", headers=token).status_code == 204
    assert client.post(f"/runs/{first}/stop", headers=token).status_code == 204
    assert client.post(f"/runs/{running}/stop", headers=token).status_code == 204
    assert [j.id for j in queue.queued()] == [second]
    time.sleep(0.05)
    assert f'id="end-{running}"' in client.get("/parts/runs/active").text
    assert "did not stop when asked" in client.get(f"/runs/{running}/confirm-end").text
    assert client.post(f"/runs/{running}/end", headers=token).status_code == 400
    assert job(queue, running).status is JobStatus.STOPPING
    assert client.post(f"/runs/{running}/end", headers=token, data={"confirmed": "yes"}).status_code == 204

    assert until_ended(queue, running).status is JobStatus.STOPPED
    actions = [(a.action, a.status) for a in dashboard.database.recent_actions()]
    assert actions[:2] == [("jobs.kill", "done"), ("jobs.kill", "refused")]
    assert actions[2:] == [("jobs.stop", "done"), ("jobs.stop", "done"), ("jobs.front", "done")]


def test_the_application_runs_the_queue_while_it_is_up(app: FastAPI, queue: JobQueue) -> None:
    number = add(queue, "result")

    with TestClient(app, base_url=BASE_URL):
        deadline = time.monotonic() + 30
        while job(queue, number).status is not JobStatus.FINISHED:
            assert time.monotonic() < deadline
            time.sleep(0.05)

    assert queue._thread is None

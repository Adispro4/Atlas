"""The real ``research.py strategy-backtest`` through the queue of a real ``dashboard.py``."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from typing import TYPE_CHECKING

import httpx
import pytest
import yaml

from src.core.file_lock import is_locked
from src.dashboard.jobs import JobKind, JobQueue, JobStatus
from src.dashboard.own_db import OwnDatabase
from tests.integration.dashboard.test_dashboard_process import _free_port, _running
from tests.unit.backtest.test_strategy_runs import SINGLE, Folder
from tests.unit.dashboard.job_helpers import end_processes
from tests.unit.dashboard.workspace import write_workspace


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from src.dashboard.jobs import Job


_KIND = JobKind("strategy_backtest", "Backtest", " ".join)

# The same strategy, which takes its time over each day, so that there is something to watch and stop.
_SLOW = SINGLE.replace(
    '        price = float(data["close"]', '        time.sleep(0.15)\n        price = float(data["close"]'
)
_SLOW = _SLOW.replace("class Buyer", "import time\n\n\nclass Buyer").replace('"buyer"', '"slow"')


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, int, JobQueue]]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DEV_MODE", raising=False)
    port = _free_port()
    write_workspace(tmp_path, port)
    stored = Folder(tmp_path)
    stored.bars("AAA")
    stored.rates()
    # research.py loads strategies from here, relative to the folder it runs in.
    implementations = tmp_path / "src" / "strategy" / "implementations"
    implementations.mkdir(parents=True)
    (implementations / "buyer.py").write_text(SINGLE, encoding="utf-8")
    (implementations / "slow.py").write_text(_SLOW, encoding="utf-8")
    storage = stored.settings().model_dump(mode="json", include={"storage"})
    (tmp_path / "research.yaml").write_text(yaml.safe_dump(storage), encoding="utf-8")
    # Adds jobs and reads them. The dashboard's own queue runs them.
    queue = JobQueue(OwnDatabase(tmp_path / "data" / "dashboard.sqlite"), kinds={_KIND.name: _KIND})
    try:
        yield tmp_path, port, queue
    finally:
        end_processes(queue)


def _backtest(queue: JobQueue, root: Path, strategy: str) -> int:
    request = {"strategies": [{"name": strategy, "symbol": "AAA"}], "start": "2026-02-02", "end": "2026-03-13"}
    arguments = [f"--config={root / 'research.yaml'}", "strategy-backtest", "--request", "{input}", "--json"]
    return queue.add(_KIND.name, f"Backtest of {strategy}", arguments, None, input_text=json.dumps(request))


def _wait(queue: JobQueue, number: int, condition: Callable[[Job], bool], seconds: float = 60) -> Job:
    deadline = time.monotonic() + seconds
    while True:
        job = queue.get(number)
        assert job is not None
        if condition(job):
            return job
        assert time.monotonic() < deadline, (job, queue.tail(number, 20))
        time.sleep(0.1)


def _progressing(job: Job) -> bool:
    assert job.status in (JobStatus.QUEUED, JobStatus.RUNNING), job
    return job.share is not None


def _ended(job: Job) -> bool:
    return job.status not in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.STOPPING)


def _saved_status(root: Path, run_id: str | None) -> str:
    with closing(sqlite3.connect(root / "research" / "registry.sqlite")) as connection:
        row = connection.execute("SELECT status FROM backtest_runs WHERE run_id = ?", (run_id,)).fetchone()
    return str(row[0])


def test_a_backtest_runs_to_its_end_and_another_is_stopped(folder: tuple[Path, int, JobQueue]) -> None:
    root, port, queue = folder
    url = f"http://127.0.0.1:{port}"

    with _running(root, port):
        short = _backtest(queue, root, "buyer")
        done = _wait(queue, short, _ended)
        assert done.status is JobStatus.FINISHED, (done.error, queue.tail(short, 40))
        assert done.run_id is not None
        assert _saved_status(root, done.run_id) == "finished"
        assert done.share is not None

        long = _backtest(queue, root, "slow")
        running = _wait(queue, long, _progressing)
        page = httpx.get(f"{url}/runs")
        detail = httpx.get(f"{url}/runs/{long}")
        token = re.search(r'name="atlas-token" content="([^"]+)"', page.text)
        assert token is not None
        stop = httpx.post(f"{url}/runs/{long}/stop", headers={"X-Atlas-Token": token.group(1)})
        stopped = _wait(queue, long, _ended)

    assert "Backtest of slow" in page.text
    assert "<progress" in page.text
    assert detail.status_code == 200
    assert stop.status_code == 204
    assert (stopped.status, stopped.exit_code, stopped.run_id) == (JobStatus.STOPPED, 3, running.run_id)
    assert _saved_status(root, stopped.run_id) == "stopped"


def test_a_job_outlives_the_dashboard_and_is_followed_again(folder: tuple[Path, int, JobQueue]) -> None:
    root, port, queue = folder
    url = f"http://127.0.0.1:{port}"

    with _running(root, port) as process:
        number = _backtest(queue, root, "slow")
        first = _wait(queue, number, _progressing)
        process.kill()
    assert is_locked(queue.job_folder(number) / "lock")

    with _running(root, port):
        page = httpx.get(f"{url}/runs").text
        later = _wait(queue, number, lambda job: job.share is not None and job.share > (first.share or 0))
        assert later.status is JobStatus.RUNNING
        done = _wait(queue, number, _ended)

    assert f'id="stop-{number}"' in page
    assert (done.status, done.share is not None) == (JobStatus.FINISHED, True)
    assert _saved_status(root, done.run_id) == "finished"


def test_update_from_the_page_runs_research_py(folder: tuple[Path, int, JobQueue]) -> None:
    root, port, queue = folder
    url = f"http://127.0.0.1:{port}"

    with _running(root, port):
        token = re.search(r'name="atlas-token" content="([^"]+)"', httpx.get(f"{url}/runs").text)
        assert token is not None
        # The research config of this folder has no stored prices, so research.py ends without TWS.
        (root / "data" / "historical").mkdir()
        queued = httpx.post(
            f"{url}/runs/update-prices",
            headers={"X-Atlas-Token": token.group(1)},
            data={"scope": "all", "confirmed": "yes"},
        )
        done = _wait(queue, 1, _ended)
        detail = httpx.get(f"{url}/runs/1").text

    assert queued.status_code == 204
    assert done.status is JobStatus.FINISHED, (done.error, queue.tail(1, 40))
    assert "No tracked contracts found in metadata" in detail

"""``POST /strategies/preview``, with a stand-in for ``research.py`` and once with the real one."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.core.file_lock import is_locked
from src.dashboard import preview_routes
from src.data.historical.parquet_store import ParquetStore
from tests.unit.strategy.built import single
from tests.unit.strategy.test_components import walk


if TYPE_CHECKING:
    from fastapi.testclient import TestClient
    from httpx import Response

    from src.dashboard.rendering import Dashboard


_FAKE = Path(__file__).with_name("fake_preview.py")
_URL = "/strategies/preview"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preview_routes, "_SCRIPT", _FAKE)


def post(client: TestClient, dashboard: Dashboard, body: Any, **headers: str) -> Response:
    sent = {"X-Atlas-Token": dashboard.token, "Content-Type": "application/json"} | headers
    content = body if isinstance(body, bytes) else None
    return client.post(_URL, headers=sent, content=content, json=None if content is not None else body)


def text_of(response: Response) -> str:
    answer = response.json()
    assert answer["ok"] is False
    return str(answer["problems"][0]["text"])


def until(condition: Any, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.usefixtures("fake")
def test_the_answer_of_the_command_is_passed_on(client: TestClient, dashboard: Dashboard) -> None:
    response = post(client, dashboard, {"definition": {"name": "é"}})

    assert response.status_code == 200
    answer = response.json()
    assert answer["draft"] == {"definition": {"name": "é"}}
    assert answer["arguments"] == [f"--config={dashboard.settings.research_config_path}", "preview", "-"]


@pytest.mark.usefixtures("fake")
def test_what_the_command_refuses_is_passed_on(client: TestClient, dashboard: Dashboard) -> None:
    response = post(client, dashboard, {"mode": "refuse"})

    assert (response.status_code, text_of(response)) == (200, "No prices of KO.")


@pytest.mark.usefixtures("fake")
@pytest.mark.parametrize("mode", ["crash", "text"])
def test_a_command_without_an_answer_says_little_and_logs_the_rest(
    client: TestClient, dashboard: Dashboard, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    with caplog.at_level(logging.WARNING):
        response = post(client, dashboard, {"mode": mode})

    assert response.status_code == 500
    assert "did not work" in text_of(response)
    assert "secret" not in response.text
    assert ("a secret detail" if mode == "crash" else "this is not JSON") in caplog.text


@pytest.mark.usefixtures("fake")
def test_a_command_that_takes_too_long_is_ended(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch, workspace: Path
) -> None:
    monkeypatch.setattr(preview_routes, "_TIMEOUT_SECONDS", 3)
    lock = workspace / "held.lock"

    response = post(client, dashboard, {"mode": "hold", "lock": str(lock)})

    assert (response.status_code, text_of(response)) == (504, "The preview took more than 3 seconds and was stopped.")
    assert not is_locked(lock)
    assert post(client, dashboard, {}).status_code == 200  # the next one can run


@pytest.mark.usefixtures("fake")
def test_only_one_preview_runs_at_a_time(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    started, go = workspace / "started", workspace / "go"
    first: list[Response] = []
    thread = threading.Thread(
        target=lambda: first.append(
            post(client, dashboard, {"mode": "wait", "started": str(started), "go": str(go)}),
        )
    )
    thread.start()
    try:
        until(started.exists)
        second = post(client, dashboard, {})
    finally:
        go.touch()
        thread.join(timeout=60)

    assert (second.status_code, text_of(second)) == (429, "Another preview is being made. Try again in a moment.")
    assert first[0].status_code == 200
    assert post(client, dashboard, {}).status_code == 200


@pytest.mark.usefixtures("fake")
def test_the_size_limit(client: TestClient, dashboard: Dashboard) -> None:
    largest = b'"' + b"a" * (preview_routes.MAX_DRAFT_BYTES - 2) + b'"'

    assert post(client, dashboard, largest).status_code != 413
    too_large = post(client, dashboard, largest + b" ")
    assert (too_large.status_code, text_of(too_large)) == (413, "The strategy is too large for a preview.")


@pytest.mark.parametrize(
    ("body", "headers", "status"),
    [
        (b"{", {}, 400),
        (b"\xff", {}, 400),
        (b"[" * 100_000, {}, 400),
        (b"{}", {"Content-Type": "text/plain"}, 415),
        (b"a=1", {"Content-Type": "application/x-www-form-urlencoded"}, 415),
    ],
    ids=["cut-off", "not-text", "too-deep", "plain-text", "form"],
)
def test_only_json_is_read(
    client: TestClient,
    dashboard: Dashboard,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    headers: dict[str, str],
    status: int,
) -> None:
    monkeypatch.setattr(preview_routes, "_SCRIPT", Path("there is no script, so none is started"))

    assert post(client, dashboard, body, **headers).status_code == status


def test_it_needs_the_token(client: TestClient) -> None:
    assert client.post(_URL, json={}).status_code == 403


def test_the_process_ends_when_the_dashboard_does(workspace: Path) -> None:
    lock = workspace / "held.lock"
    wrapper = preview_routes._WRAPPER
    # Plays the dashboard: it starts the process, waits until it works, and ends without stopping it.
    parent = (
        "import json, os, subprocess, sys, time\n"
        "from src.core.file_lock import is_locked\n"
        "from pathlib import Path\n"
        f"command = [sys.executable, {str(wrapper)!r}, str(os.getpid()), {str(_FAKE)!r}]\n"
        "child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL)\n"
        f"child.stdin.write(json.dumps({{'mode': 'hold', 'lock': {str(lock)!r}}}).encode())\n"
        "child.stdin.close()\n"
        "deadline = time.monotonic() + 30\n"
        f"while not is_locked(Path({str(lock)!r})):\n"
        "    assert time.monotonic() < deadline\n"
        "    time.sleep(0.02)\n"
    )
    root = Path(preview_routes.__file__).resolve().parents[2]

    subprocess.run([sys.executable, "-c", parent], cwd=root, check=True, timeout=60)  # noqa: S603

    until(lambda: not is_locked(lock), seconds=10)


def test_the_real_command_answers(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    body = {"definition": single("dip"), "symbol": "KO"}
    missing = post(client, dashboard, body)
    assert (missing.status_code, missing.json()["problems"][0]["field"]) == (200, "symbol")

    storage = Path(dashboard.settings.research.storage.historical_data_path).resolve()
    assert storage.is_relative_to(workspace)
    ParquetStore(storage).write(walk(40), "KO", "STK", "1 day")

    answer = post(client, dashboard, body).json()
    assert answer["ok"], answer
    assert (answer["preview"]["days"], answer["bars"]["KO"]["count"]) == (40, 40)

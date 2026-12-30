"""``dashboard.py`` as a process of its own, on a free port in a temporary folder."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest

from tests.unit.dashboard.workspace import make_databases, write_workspace


if TYPE_CHECKING:
    from collections.abc import Iterator


_SCRIPT = Path(__file__).resolve().parents[3] / "dashboard.py"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, int]:
    monkeypatch.chdir(tmp_path)
    port = _free_port()
    write_workspace(tmp_path, port)
    make_databases(tmp_path / "data" / "live_state.sqlite", tmp_path / "data" / "audit.sqlite")
    return tmp_path, port


def _command(*arguments: str) -> list[str]:
    return [sys.executable, str(_SCRIPT), *arguments]


@contextmanager
def _running(root: Path, port: int, *arguments: str, env: dict[str, str] | None = None) -> Iterator[subprocess.Popen]:
    process = subprocess.Popen(
        _command(*arguments),
        cwd=root,
        env={**os.environ, **(env or {})},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                httpx.get(f"http://127.0.0.1:{port}/parts/status", timeout=2)
                break
            except httpx.TransportError:
                if process.poll() is not None or time.monotonic() > deadline:
                    process.kill()
                    pytest.fail(f"The dashboard did not start: {process.communicate()}")
                time.sleep(0.1)
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)


def _trading_files(root: Path) -> dict[str, str]:
    return {name: hashlib.sha256((root / "data" / name).read_bytes()).hexdigest() for name in _DATABASES}


_DATABASES = ("live_state.sqlite", "audit.sqlite")


def test_serves_refuses_a_second_and_leaves_trading_files_alone(folder: tuple[Path, int]) -> None:
    root, port = folder
    before = _trading_files(root)
    url = f"http://127.0.0.1:{port}"

    with _running(root, port) as process:
        overview = httpx.get(f"{url}/")
        system = httpx.get(f"{url}/system")
        foreign = httpx.get(f"{url}/", headers={"Host": "evil.example"})
        second = subprocess.run(_command(), cwd=root, capture_output=True, text=True, timeout=60, check=False)
        still = httpx.get(f"{url}/")
        process.kill()

    assert (overview.status_code, system.status_code, foreign.status_code, still.status_code) == (200, 200, 400, 200)
    assert "USD\u00a0101,234.56" in overview.text
    assert second.returncode == 1
    assert len(second.stderr.strip().splitlines()) == 1
    assert "already runs" in second.stderr
    assert url in second.stderr
    assert _trading_files(root) == before
    assert not (root / "data" / "KILLSWITCH_PAPER").exists()

    log = [json.loads(line) for line in (root / "logs" / "dashboard.jsonl").read_text(encoding="utf-8").splitlines()]
    messages = [entry["message"] for entry in log]
    assert any("Dashboard listens on" in message for message in messages)
    # uvicorn logs into the same file, and the refresh of the pages writes no lines.
    assert any("Uvicorn running" in message or "Started server process" in message for message in messages)
    assert not any("GET /" in message and "Refused" not in message for message in messages)


def test_listens_on_this_computer_only(folder: tuple[Path, int]) -> None:
    root, port = folder
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # no packet is sent: this only chooses the outgoing address
        except OSError:
            pytest.skip("this machine has no network address besides 127.0.0.1")
        address = probe.getsockname()[0]

    with _running(root, port), pytest.raises(httpx.TransportError):
        httpx.get(f"http://{address}:{port}/", timeout=2, trust_env=False)


def test_second_dashboard_on_another_port_cannot_take_the_log(folder: tuple[Path, int]) -> None:
    root, port = folder
    other = root / "config" / "other.yaml"
    other.write_text(f"port: {_free_port()}\naccounts: [config/config.yaml]\n", encoding="utf-8")

    with _running(root, port):
        second = subprocess.run(
            _command("--config", str(other)), cwd=root, capture_output=True, text=True, timeout=60, check=False
        )

    assert second.returncode == 1
    assert "Another process writes to" in second.stderr
    assert "Traceback" not in second.stderr


def test_wrong_settings_end_with_one_line(tmp_path: Path) -> None:
    done = subprocess.run(_command(), cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False)

    assert done.returncode == 1
    assert len(done.stderr.strip().splitlines()) == 1
    assert "dashboard.yaml" in done.stderr
    assert not (tmp_path / "data").exists()


def test_there_is_no_option_for_another_address(tmp_path: Path) -> None:
    command = _command("--host", "0.0.0.0")  # noqa: S104 - to be refused
    done = subprocess.run(
        command,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 2
    assert "unrecognized arguments" in done.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGINT for another process")
def test_ctrl_c_stops_without_an_error(folder: tuple[Path, int]) -> None:
    root, port = folder

    with _running(root, port) as process:
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=30)

    assert process.returncode == 0, err
    assert f"Atlas dashboard: http://127.0.0.1:{port}" in out
    assert "Traceback" not in err


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for the browser is a POSIX command")
def test_open_starts_the_browser_once_it_listens(folder: tuple[Path, int]) -> None:
    root, port = folder
    opened = root / "opened.txt"
    browser = root / "browser.py"
    browser.write_text("import pathlib, sys\npathlib.Path(sys.argv[1]).write_text(sys.argv[2])\n", encoding="utf-8")

    with _running(root, port, "--open", env={"BROWSER": f"{sys.executable} {browser} {opened} %s"}):
        deadline = time.monotonic() + 15
        while not opened.exists() or not opened.read_text(encoding="utf-8"):
            assert time.monotonic() < deadline, "the browser was not started"
            time.sleep(0.1)

    assert opened.read_text(encoding="utf-8") == f"http://127.0.0.1:{port}"

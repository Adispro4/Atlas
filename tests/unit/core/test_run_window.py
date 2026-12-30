"""Downloads wait while a trading run is near."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.core.file_lock import is_locked
from src.core.run_window import run_window_lock, running_accounts, trading_lock, wait_for_trading_runs


if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def test_nothing_runs_without_lock_files() -> None:
    assert running_accounts() == []
    wait_for_trading_runs(sleep=lambda _: pytest.fail("waited for nothing"))


def test_names_the_accounts_that_run() -> None:
    paper, live = run_window_lock("paper"), run_window_lock("live")
    with paper:
        with live:
            assert running_accounts() == ["live", "paper"]
        assert running_accounts() == ["paper"]
    assert running_accounts() == []  # the files are still there, but nobody holds them


def test_waits_until_every_run_is_over() -> None:
    paper, live = run_window_lock("paper"), run_window_lock("live")
    paper.acquire()
    live.acquire()
    still_running = [paper, live]
    wait_for_trading_runs(sleep=lambda _: still_running.pop().release())
    assert still_running == []


def test_tells_whether_a_trading_process_runs() -> None:
    path = trading_lock("paper").path
    assert not is_locked(path)
    assert not path.exists()  # looking creates nothing
    with trading_lock("paper"):
        assert is_locked(path)
        assert not is_locked(trading_lock("live").path)
    assert not is_locked(path)

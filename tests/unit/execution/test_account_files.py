"""One trading process for the files of one account."""

from __future__ import annotations

import socket
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import pytest

from src.core.config import SystemConfig
from src.core.errors import ConfigurationError
from src.execution.account_files import AccountFiles


if TYPE_CHECKING:
    from pathlib import Path


def _free_port() -> int:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _config(tmp_path: Path, mode: str = "paper", **changes: object) -> SystemConfig:
    storage = {
        "live_state_db": str(tmp_path / f"{mode}_state.sqlite"),
        "audit_db": str(tmp_path / f"{mode}_audit.sqlite"),
    }
    port = changes.pop("api_port", None) or _free_port()
    return SystemConfig(ibkr={"trading_mode": mode}, storage=storage | changes, monitoring={"api_port": port})


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def test_paper_and_live_run_side_by_side(tmp_path: Path) -> None:
    paper, live = AccountFiles(_config(tmp_path)), AccountFiles(_config(tmp_path, "live"))
    paper.claim()
    live.claim()
    paper.release()
    live.release()


def test_same_account_twice_is_refused_until_released(tmp_path: Path) -> None:
    first = AccountFiles(_config(tmp_path))
    first.claim()
    second = AccountFiles(_config(tmp_path, live_state_db=str(tmp_path / "other.sqlite")))
    with pytest.raises(ConfigurationError, match="paper trading"):
        second.claim()
    first.release()
    second.claim()
    second.release()


@pytest.mark.parametrize("setting", ["live_state_db", "audit_db"])
def test_two_accounts_cannot_share_a_database(tmp_path: Path, setting: str) -> None:
    paper_config = _config(tmp_path)
    paper = AccountFiles(paper_config)
    paper.claim()
    live = AccountFiles(_config(tmp_path, "live", **{setting: getattr(paper_config.storage, setting)}))
    with pytest.raises(ConfigurationError, match="files of its own"):
        live.claim()
    paper.release()


def test_a_refused_claim_keeps_nothing(tmp_path: Path) -> None:
    paper_config = _config(tmp_path)
    paper = AccountFiles(paper_config)
    paper.claim()
    refused = AccountFiles(_config(tmp_path, "live", audit_db=paper_config.storage.audit_db))
    with pytest.raises(ConfigurationError):
        refused.claim()
    live = AccountFiles(_config(tmp_path, "live"))
    live.claim()
    live.release()
    paper.release()


def test_one_file_for_both_databases_is_refused(tmp_path: Path) -> None:
    same = str(tmp_path / "one.sqlite")
    with pytest.raises(ConfigurationError, match="same file"):
        AccountFiles(_config(tmp_path, live_state_db=same, audit_db=same)).claim()


@pytest.mark.parametrize(("mode", "allowed"), [("paper", True), ("live", False)])
def test_state_of_another_account_is_refused(tmp_path: Path, mode: str, allowed: bool) -> None:
    """The paper positions, or its high water mark, must never be used for real money."""
    state = tmp_path / "state.sqlite"
    with closing(sqlite3.connect(state)) as connection:
        connection.execute("CREATE TABLE session_state (id INTEGER PRIMARY KEY, trading_mode TEXT)")
        connection.execute("INSERT INTO session_state VALUES (1, 'paper')")
        connection.commit()
    files = AccountFiles(_config(tmp_path, mode, live_state_db=str(state)))
    if allowed:
        files.claim()
        files.release()
    else:
        with pytest.raises(ConfigurationError, match="belongs to paper trading"):
            files.claim()


def test_damaged_state_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "state.sqlite"
    state.write_bytes(b"not a database" * 100)
    with pytest.raises(ConfigurationError, match="Cannot read"):
        AccountFiles(_config(tmp_path, live_state_db=str(state))).claim()


def test_api_port_in_use_is_refused(tmp_path: Path) -> None:
    with closing(socket.socket()) as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        with pytest.raises(ConfigurationError, match="port"):
            AccountFiles(_config(tmp_path, api_port=other.getsockname()[1])).claim()

"""The kill switch in the bar, its page, and what keeps working when other things are broken (R25 to R27, R40)."""

from __future__ import annotations

import os
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from src.core.run_window import trading_lock
from src.dashboard.app import create_app
from src.dashboard.settings import load_settings
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.trading_helpers import add_order, live_state, sql, strategy, write_accounts
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path)
    return tmp_path


@pytest.fixture
def app_client(workspace: Path) -> TestClient:
    return TestClient(create_app(load_settings(workspace / "config" / "dashboard.yaml")), base_url=BASE_URL)


@pytest.fixture
def board(app_client: TestClient) -> Dashboard:
    result: Dashboard = app_client.app.state.dashboard  # type: ignore[attr-defined]
    return result


def _account(board: Dashboard, mode: str = "paper") -> Account:
    return board.trading[mode].account


def _press(client: TestClient, board: Dashboard, mode: str = "paper") -> tuple[int, dict[str, str]]:
    response = client.post(f"/trading/{mode}/kill-switch", headers={"X-Atlas-Token": board.token})
    return response.status_code, response.json()


def _dialog(text: str, mode: str) -> str:
    return text.split(f'id="kill-{mode}"')[1].split("</dialog>")[0]


def _shown(dialog: str) -> str:
    """Which of the texts about the state is not hidden."""
    [variant] = [name for name, hidden in re.findall(r'data-when="(\w+)"( hidden)?>', dialog) if not hidden]
    return variant


@pytest.mark.parametrize("page", ["/", "/system", "/trading/paper", "/trading/paper/kill-switch", "/runs"])
def test_every_page_has_a_button_and_a_dialog_for_each_account(app_client: TestClient, page: str) -> None:
    text = app_client.get(page).text

    assert 'data-kill-open="kill-paper"' in text
    assert 'data-kill-open="kill-live"' in text
    assert "Close all positions" in _dialog(text, "paper")
    assert "LIVE account. It trades real money" in _dialog(text, "live")
    assert "LIVE account. It trades real money" not in _dialog(text, "paper")


def test_error_pages_have_none(app_client: TestClient) -> None:
    text = app_client.get("/nothing-here").text

    assert "data-kill-open" not in text
    assert "<dialog" not in text


def test_the_dialog_says_what_holds_for_the_state(
    app_client: TestClient, board: Dashboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _shown(_dialog(app_client.get("/").text, "paper")) == "stopped"

    board.trading["paper"]._last = None
    with trading_lock("paper"):
        text = app_client.get("/").text
        assert _shown(_dialog(text, "paper")) == "unknown"  # starting: both cases
        assert 'data-variant="unknown"' in app_client.get("/parts/status").text

        monkeypatch.setattr(board.trading["paper"].client, "state", lambda: live_state(strategy()))
        board.trading["paper"]._last = None
        assert _shown(_dialog(app_client.get("/").text, "paper")) == "running"
        assert 'data-variant="running"' in app_client.get("/parts/status").text


def test_the_switch_is_set_with_one_request_and_recorded(app_client: TestClient, board: Dashboard) -> None:
    status, answer = _press(app_client, board)

    assert (status, answer["status"]) == (200, "done")
    assert "nothing is closed" in answer["message"]
    assert _account(board).kill_switch_file.exists()
    assert not _account(board, "live").kill_switch_file.exists(), "the other account is not touched"
    action = board.database.recent_actions()[0]
    assert (action.action, action.target, action.status) == ("trading.kill_switch", "paper", "done")
    assert board.trading["live"].look(fresh=True).state.value == "Stopped"


def test_the_switch_needs_the_token_of_the_page(app_client: TestClient, board: Dashboard) -> None:
    assert app_client.post("/trading/paper/kill-switch").status_code == 403
    assert app_client.post("/trading/paper/kill-switch", headers={"X-Atlas-Token": "x"}).status_code == 403
    assert not _account(board).kill_switch_file.exists()


def test_the_switch_of_an_unknown_account(app_client: TestClient, board: Dashboard) -> None:
    response = app_client.post("/trading/dry_run/kill-switch", headers={"X-Atlas-Token": board.token})

    assert response.status_code == 404
    assert app_client.get("/trading/dry_run/kill-switch").status_code == 404


def test_it_works_with_a_broken_dashboard_database(app_client: TestClient, board: Dashboard) -> None:
    board.database.path.write_bytes(b"not a database " * 500)
    for extra in ("-wal", "-shm"):
        board.database.path.with_name(board.database.path.name + extra).unlink(missing_ok=True)

    status, answer = _press(app_client, board)

    assert (status, answer["status"]) == (200, "done")
    assert _account(board).kill_switch_file.exists()
    page = app_client.get("/trading/paper/kill-switch")
    assert page.status_code == 200
    assert "The kill switch is on" in page.text
    assert app_client.get("/trading/paper").status_code == 200


def test_a_file_that_cannot_be_made_is_said(app_client: TestClient, board: Dashboard, workspace: Path) -> None:
    (workspace / "blocked").write_text("a file", encoding="utf-8")
    process = board.trading["paper"]
    account = process.account
    process.account = type(account)(**{**vars(account), "kill_switch_file": workspace / "blocked" / "KILLSWITCH_PAPER"})

    status, answer = _press(app_client, board)

    assert (status, answer["status"]) == (500, "failed")
    assert "Close the positions in TWS" in answer["message"]


def test_the_page_while_the_switch_is_off(app_client: TestClient) -> None:
    text = app_client.get("/trading/paper/kill-switch").text

    assert "The kill switch of this account is off" in text
    assert "To trade again" not in text
    assert "has not recorded anything yet" in text


def test_positions_that_are_left_after_the_process_ended(app_client: TestClient, board: Dashboard) -> None:
    account = _account(board)
    make_databases(account.state_db, account.audit_db)
    add_order(account.audit_db, "s", status="SUBMITTED")
    add_order(account.audit_db, "s", status="FILLED", order_id=2)
    account.kill_switch_file.write_text("", encoding="utf-8")

    text = app_client.get("/trading/paper/kill-switch").text

    assert "Atlas has ended, and these positions were still open" in text
    assert "5 SYM0 (s), 5 SYM1 (s)" in text
    assert "wait at IBKR for the next opening" in text
    assert "TWS has the last word" in text
    assert "These figures were written at" in text
    assert str(account.kill_switch_file) in text
    assert "Delete this file by hand" in text
    assert "<td>SUBMITTED</td>" in text
    assert "<td>FILLED</td>" not in text
    assert "Close them in TWS" not in text
    assert account.kill_switch_file.exists()


def test_closing_and_then_no_sign(app_client: TestClient, board: Dashboard, monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account(board)
    make_databases(account.state_db, account.audit_db)
    account.kill_switch_file.write_text("", encoding="utf-8")

    with trading_lock("paper"):
        text = app_client.get("/parts/trading/paper/kill-switch").text
        assert "Closing." in text
        assert "no sign for over a minute" not in text

        old = time.time() - 3600
        os.utime(account.kill_switch_file, (old, old))
        sql(
            account.state_db,
            "UPDATE session_state SET last_heartbeat_time = ?",
            datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
        )
        board.trading["paper"]._last = None
        assert "no sign for over a minute. Close them in TWS" in app_client.get("/parts/trading/paper/kill-switch").text


def test_databases_that_cannot_be_read_are_named(app_client: TestClient, board: Dashboard) -> None:
    account = _account(board)
    account.state_db.write_bytes(b"not a database " * 500)
    account.audit_db.write_bytes(b"not a database " * 500)
    account.log_file.mkdir(parents=True)

    for page in ("/trading/paper/kill-switch", "/trading/paper", "/"):
        response = app_client.get(page)
        assert response.status_code == 200, page
    assert "live_state.sqlite cannot be read" in app_client.get("/trading/paper/kill-switch").text

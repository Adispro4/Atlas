"""What the pages show."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from src.core.run_window import trading_lock
from src.dashboard.navigation import Navigation, Page, Section
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


_REPOSITORY = Path(__file__).resolve().parents[3]


def test_overview_before_anything_has_traded(client: TestClient, workspace: Path) -> None:
    text = client.get("/").text

    assert text.count("Stopped") == 4  # the top bar and the card of both accounts
    assert "Nothing recorded yet" in text
    assert str(workspace / "config" / "config_live.yaml") in text
    assert "kill switch has halted" not in text


def test_stored_figures_of_a_stopped_account_are_marked_as_old(client: TestClient, settings: Settings) -> None:
    make_databases(settings.accounts[0].state_db, settings.accounts[0].audit_db)

    text = client.get("/").text

    assert "Last recorded equity" in text
    assert "USD\u00a0101,234.56" in text
    assert "For 20 Mar 2026, as of just now" in text
    assert "As of just now" in text
    assert "does not store GBP values yet" in text


def test_figures_of_a_running_account(client: TestClient, settings: Settings) -> None:
    make_databases(settings.accounts[0].state_db, settings.accounts[0].audit_db)

    with trading_lock("paper"):
        text = client.get("/parts/overview").text

    assert "Running" in text
    assert "Last recorded equity" not in text
    assert "For 20 Mar 2026, recorded just now" in text


def test_halted_account_says_what_to_do(client: TestClient, settings: Settings) -> None:
    live = settings.accounts[1]
    live.kill_switch_file.write_text("", encoding="utf-8")

    text = client.get("/").text

    assert "Halted" in text
    assert str(live.kill_switch_file) in text
    assert "Atlas never deletes this file" in text
    assert "then delete it by hand" in text
    assert "The trading process does not run." in text
    assert live.kill_switch_file.exists()
    with trading_lock("live"):
        assert "The trading process still runs." in client.get("/parts/overview").text


def test_problem_with_a_database_is_on_the_page(client: TestClient, settings: Settings) -> None:
    settings.accounts[0].audit_db.write_bytes(b"not a database " * 500)

    response = client.get("/")

    assert response.status_code == 200
    assert "audit.sqlite cannot be read: file is not a database" in response.text


def test_status_part_names_the_accounts_and_this_start(client: TestClient, dashboard: Dashboard) -> None:
    text = client.get("/parts/status").text

    assert "PAPER" in text
    assert "LIVE" in text
    assert f'data-instance="{dashboard.instance}"' in text
    assert dashboard.token not in text


def test_switches_change_the_pages(client: TestClient, dashboard: Dashboard) -> None:
    token = {"X-Atlas-Token": dashboard.token}
    assert "data-theme" not in client.get("/").text

    theme = client.post("/settings/theme", data={"value": "dark"}, headers=token)
    client.post("/settings/currency", data={"value": "USD"}, headers=token)

    assert theme.headers["HX-Refresh"] == "true"
    text = client.get("/").text
    assert '<html lang="en" data-theme="dark">' in text
    assert 'aria-pressed="true">USD</button>' in text
    assert "does not store GBP values" not in text


def test_system_page(client: TestClient, dashboard: Dashboard, settings: Settings) -> None:
    make_databases(settings.accounts[0].state_db, settings.accounts[0].audit_db)
    client.post("/settings/theme", data={"value": "light"}, headers={"X-Atlas-Token": dashboard.token})

    text = client.get("/system").text

    assert str(settings.accounts[0].state_db) in text
    assert str(settings.accounts[1].log_file) in text
    assert "Not there yet" in text
    assert "http://127.0.0.1:8420" in text
    assert "The theme is light." in text
    assert "value: light" in text
    assert "operator from testclient" in text
    assert "No actions recorded yet." not in text


def test_system_page_without_actions(client: TestClient) -> None:
    assert "No actions recorded yet." in client.get("/system").text


def test_navigation_leaves_out_empty_sections(client: TestClient) -> None:
    text = client.get("/system").text

    assert ">Trading</p>" in text
    assert ">System</p>" in text
    assert '<a href="/system" aria-current="page">System</a>' in text

    navigation = Navigation()
    navigation.add(Page("System", "/system", Section.SYSTEM))
    assert [section for section, _ in navigation.sections()] == [Section.SYSTEM]


def test_navigation_order_and_double_pages() -> None:
    navigation = Navigation()
    system = Page("System", "/system", Section.SYSTEM)
    data = Page("Data", "/data", Section.RESEARCH)
    navigation.add(system, data)

    assert navigation.sections() == [(Section.RESEARCH, [data]), (Section.SYSTEM, [system])]
    with pytest.raises(ValueError, match="twice"):
        navigation.add(Page("Other", "/data", Section.TRADING))


def test_the_api_of_live_does_not_load_the_dashboard() -> None:
    code = (
        "import sys; from src.dashboard import create_position_app; "
        "loaded = {'jinja2', 'src.dashboard.app', 'src.dashboard.store', 'src.dashboard.settings'} & set(sys.modules); "
        "sys.exit(str(sorted(loaded)) if loaded else 0)"
    )

    done = subprocess.run([sys.executable, "-c", code], cwd=_REPOSITORY, capture_output=True, text=True, check=False)  # noqa: S603

    assert done.returncode == 0, done.stderr
